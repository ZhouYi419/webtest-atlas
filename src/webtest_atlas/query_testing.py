"""按既定计划核对查询现场。执行端计算断言，模型只选择目标、场景和浏览器操作。"""

import base64
import json
import re
from collections import Counter
from datetime import date
from typing import Literal
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field

from . import query_knowledge as knowledge
from .query_report import VERDICT_LABELS as _LABELS
from .site_config import SiteConfigError, _seal, _unseal
from .store import _utc_now


class Scenario(BaseModel):
    """一个场景只描述事先要验证的条件，不能从这里传入实际结果或通过标记。"""

    model_config = ConfigDict(extra="forbid", strict=True)
    name: str = Field(min_length=1, max_length=100)
    kind: Literal["match", "empty", "filter", "reset", "pagination", "detail", "field", "access", "form"]
    conditions: dict[str, str] = Field(default_factory=dict, max_length=8)
    field: str = Field(default="", max_length=80)
    control: Literal["", "text", "textarea", "number", "radio", "checkbox", "select", "date", "button", "file"] = ""
    columns: dict[str, str] = Field(default_factory=dict, max_length=8)


class TestPlan(BaseModel):
    """模块与操作使用已学名称，条件键为实际表单字段，列名不同时在 columns 给出对应关系。"""

    model_config = ConfigDict(extra="forbid", strict=True)
    module: str = Field(min_length=1, max_length=100)
    operation: str = Field(min_length=1, max_length=100)
    scenarios: list[Scenario] = Field(min_length=1, max_length=30)


class QueryRule(BaseModel):
    """用户明确给出的断言，when 为空时仅对相应操作下的通用规则生效。"""

    model_config = ConfigDict(extra="forbid", strict=True)
    kind: Literal["found", "empty", "equals", "empty_text", "exact", "contains", "required",
                  "min_length", "max_length", "minimum", "maximum", "max_bytes"]
    when: dict[str, str] = Field(default_factory=dict, max_length=8)
    field: str = Field(default="", max_length=80)
    expected: str = Field(default="", max_length=160)


def _json(data):
    """使用同一序列化方式保留中文、条件名和原始字段边界。"""
    return json.dumps(data, ensure_ascii=False, separators=(",", ":"))


def _context(state):
    """工作现场只在正在执行的原任务中解密，历史判定使用已脱敏的独立证据。"""
    return _unseal(state["test_context"], state["run_id"] + "/test") if state["test_context"] else {}


def _save_context(db, run, context):
    """在动作或计划所在的事务内更新现场，结案时由任务统一清除。"""
    db.execute("UPDATE exploration_runs SET test_context=? WHERE run_id=?", (_seal(context, run + "/test"), run))


def _test_state(db, run):
    """限定为使用查询测试入口创建的任务，防止普通浏览被当成用例。"""
    state = db.execute("SELECT * FROM exploration_runs WHERE run_id=? AND test_plan IS NOT NULL", (run,)).fetchone()
    if not state:
        raise SiteConfigError("请用 mode=test 启动查询测试。")
    return state


def test_report(db, run, *, summary=False):
    """按原计划顺序列出结果、未完成项及独立的恢复状态，补判不改写原结论。"""
    state = db.execute("""SELECT test_plan,step_count,step_limit,deadline_at,stop_requested,stop_reason
                          FROM exploration_runs WHERE run_id=? AND test_plan IS NOT NULL""", (run,)).fetchone()
    if not state:
        return None
    plan = json.loads(state["test_plan"])
    results, additions = {}, []
    for item in db.execute("SELECT * FROM query_results WHERE run_id=? ORDER BY step", (run,)):
        result = {"step": item["step"], "scenario": item["scenario"], "verdict": item["verdict"]}
        if not summary:
            proof = json.loads(item["evidence"])
            proof.pop("facts", None)
            result.update(proof)
            if item["screenshot"] and plan["scenarios"][item["scenario"] - 1]["kind"] != "form":
                result["screenshot"] = item["screenshot"]
        if item["reassesses"] is not None:
            additions.append({**result, "reassesses": item["reassesses"]})
        else:
            results[item["scenario"]] = result
    counts = Counter(result["verdict"] for result in results.values())
    cases = []
    for n, case in enumerate(plan.get("scenarios", []), 1):
        item = {"scenario": n, "name": case["name"], "kind": case["kind"], "conditions": case["conditions"],
                "field": case.get("field", ""), "control": case.get("control", ""),
                **results.get(n, {"verdict": "pending"})}
        if case["kind"] == "function":
            item["check"] = case["check"]
            if case.get("blocked") and item["verdict"] == "pending":
                item["reason"] = case["blocked"]
        # 旧版可能将看到的资料值当作查询条件，并在自由说明中复述。保留原结论与编号，回查只给证据边界。
        if case["kind"] == "field" and item["verdict"] == "undetermined" and not item.get("action_step"):
            item["conditions"] = {}
            if not summary:
                item.pop("reason", None)
                item.update(actual="未取得该场景的独立查询或控件检查证据。",
                            expected="需要对目标字段做实际检查")
        cases.append(item)
    extra = {}
    if plan.get("functional"):
        record = db.execute("""SELECT permission,recovery,active_case,recovery_note FROM functional_runs
                             WHERE run_id=?""", (run,)).fetchone()
        extra = {"functional": True, "depth": plan["depth"], "omitted": plan["omitted"],
                 "environment": plan["environment"], **dict(record)}
    return {"module": plan.get("module"), "operation": plan.get("operation"), "cases": cases, **extra,
            "counts": {key: counts[key] for key in _LABELS}, "pending": len(cases) - len(results),
            "reassessments": additions, "step_count": state["step_count"], "step_limit": state["step_limit"],
            "deadline_at": state["deadline_at"], "stop_requested": bool(state["stop_requested"]),
            "stop_reason": state["stop_reason"]}


def _validate_plan(plan):
    """分开验证查询和表单展示计划，禁止用个人资料值充当展示检查的查询条件。"""
    names, checks = set(), set()
    parts = [plan["module"], plan["operation"]]
    kinds = {case["kind"] for case in plan["scenarios"]}
    if "form" in kinds and kinds != {"form"}:
        raise SiteConfigError("表单展示只读核对当前页面。请将这一页的检查统一登记为 form，不混入查询动作。")
    if not all(any(c.isalnum() for c in label) for label in parts):
        raise SiteConfigError("请给出可辨识的模块与操作名。")
    for case in plan["scenarios"]:
        if case["name"] in names:
            raise SiteConfigError("测试场景重名，请为每种查询使用不同名称。")
        names.add(case["name"])
        if case["kind"] == "form":
            if not case["field"] or case["conditions"] or case["columns"]:
                raise SiteConfigError("表单检查用 field 指定标签，可用 control 指定控件类型。不要填写条件或资料值。")
            if case["field"] in checks:
                raise SiteConfigError("每个表单控件只核对一次，合并同一字段的检查。")
            checks.add(case["field"])
        elif case.get("control"):
            raise SiteConfigError("control 仅用于 form 表单检查。")
        if case["kind"] in ("match", "filter", "empty", "field", "detail") and not case["conditions"]:
            raise SiteConfigError("请用 conditions 给出实际查询条件或详情记录标识。")
        if case["kind"] == "field" and not case["field"]:
            raise SiteConfigError("字段验证需要指明 field。")
        if not case["columns"].keys() <= case["conditions"].keys():
            raise SiteConfigError("columns 只用于将条件名对应到当前结果列。")
        if case["kind"] in ("match", "filter", "empty", "field"):
            columns = {case["columns"].get(label, label) for label in case["conditions"]}
            field = case["field"] if case["kind"] == "field" and case["field"] not in columns else ""
            key = (tuple(sorted(case["conditions"].items())), field)
            if key in checks:
                raise SiteConfigError("相同条件已经包含逐行核对。请合并重复场景，只保留一次查询。")
            checks.add(key)
        parts.extend([case["name"], *case["conditions"], *case["conditions"].values(), *case["columns"].values()])
        if case["field"]:
            parts.append(case["field"])
    if any(not v.strip() or v.strip() != v or len(v) > 160 or "〔" in v or re.search(r"\bs\d+:e\d+\b", v)
           or knowledge.public_text(v) != v for v in parts):
        raise SiteConfigError("请从计划中移除私密内容、地址、空值和过长条件。")


def save_plan(store, row, plan, observation):
    """在首次查询前固定可见样本和初始条件。保持已执行项，禁止覆盖有授权边界的功能计划。"""
    run = row["run_id"]
    _validate_plan(plan)
    view = observation.get("query_view", {})
    form = plan["scenarios"][0]["kind"] == "form"
    if not view.get("columns") and any(case["kind"] == "field" and case["field"] in view.get("form_controls", {})
                                       for case in plan["scenarios"]):
        raise SiteConfigError("当前是表单控件。请用 kind=form 和 field 核对展示，省略 conditions，不按资料值查询。")
    with store._transaction() as db:
        state = _test_state(db, run)
        old = json.loads(state["test_plan"])
        if old.get("functional"):
            raise SiteConfigError("本次已有功能计划，请用 plan_function 调整剩余项，不能切换为查询。")
        context = _context(state)
        if row["account_id"] and not row["authenticated"] and any(c["kind"] != "access" for c in plan["scenarios"]):
            raise SiteConfigError("当前账号尚未核实。请先确认受保护页面，再登记查询计划。")
        if state["reused_method_id"] and any(c["kind"] != "access" for c in plan["scenarios"]):
            method = knowledge.get_method(db, row["deployment_id"], row["account_id"], state["reused_method_id"])
            if not method or not knowledge.same_operation(method, plan):
                raise SiteConfigError("测试计划的模块和操作需与本次选用的已验证方法一致。")
        if old:
            if (old["scenarios"][0]["kind"] == "form") != form:
                raise SiteConfigError("不能将表单展示检查切换成查询操作或反向切换。")
            if any(plan[k] != old[k] for k in ("module", "operation")):
                raise SiteConfigError("计划调整不能改换模块或业务操作。")
            if old != plan and context.get("last", {}).get("number", 0) > context["start"]:
                raise SiteConfigError("请先记录已执行动作的结果，再调整剩余计划。")
            for index, in db.execute("SELECT scenario FROM query_results WHERE run_id=?", (run,)):
                if index > len(plan["scenarios"]) or old["scenarios"][index - 1] != plan["scenarios"][index - 1]:
                    raise SiteConfigError("请保留已执行场景的顺序与条件，仅调整未完成项。")
        else:
            if context.get("scope") and context["scope"] != [plan["module"], plan["operation"], row["account_id"]]:
                raise SiteConfigError("仅本次的预期与计划操作或身份不同，请先核对原运行。")
            context.update(baseline=view, identity=row["account_id"],
                           start=len(json.loads(row["actions"])))
            if form:
                context["form_page"] = [observation.get("tab"), observation.get("navigation_key")]
        if old != plan:
            prefix = ("调整" if old else "") + ("表单检查计划：" if form else "查询计划：")
            store._step(db, run, "read", prefix + "、".join(c["name"] for c in plan["scenarios"]), _utc_now())
            db.execute("UPDATE exploration_runs SET test_plan=? WHERE run_id=?", (_json(plan), run))
            _save_context(db, run, context)
        rules = knowledge.operation_rules(db, row["deployment_id"], row["account_id"] if row["authenticated"] else None,
                                          plan["module"], plan["operation"])
        return {"run_id": run, "status": "running", "plan": plan, "applicable_rules": [] if form else list(rules.values()),
                **({"reason": "只读表单计划已登记。直接调用 check_test，不传 scenario，一次核对全部待检控件。"} if form else {}),
                "observation": observation}


def note_action(db, row, action, view, observation, step, action_number):
    """关联浏览器执行前读取的真实表单与记录。登录、观察、切换标签或输入本身不能充当提交。"""
    run = row["run_id"]
    state = db.execute("SELECT * FROM exploration_runs WHERE run_id=? AND test_plan IS NOT NULL", (run,)).fetchone()
    if not state or not row["observation"]:
        return
    context = _context(state)
    if "baseline" not in context:
        return
    fields = observation.get("query_view", {}).get("fields", {}) if action in ("select", "set_slider") else view.get("fields", {})
    context["last"] = {"before": view, "fields": fields, "number": action_number, "step": step,
                       "tab": observation.get("tab"), "action": action,
                       "verified": observation.get("action_network", {}).get("request_state") == "verified"}
    if context["last"]["verified"] and (proof := observation["action_network"].get("proof")):
        context["last"]["request"] = proof
    _save_context(db, run, context)


def _matches(row, conditions):
    """匹配条件时不折叠单号大小写及标点，防止把相似记录混为同一条。"""
    return all(row.get(k) == v for k, v in conditions.items())


def _applicable(rules, conditions):
    """同一检查存在通用和个案规则时取更具体者。相同优先级的冲突不自动选择。"""
    selected = {}
    for entry in sorted(rules, key=lambda item: len(item["rule"]["when"]), reverse=True):
        rule = entry["rule"]
        if not _matches(conditions, rule["when"]):
            continue
        # 编号能命中不能推出它和任意状态组合后也能命中。
        if rule["kind"] in ("found", "empty") and rule["when"] != conditions:
            continue
        key = knowledge.rule_group({**rule, "when": {}})
        previous = selected.get(key)
        if previous and len(previous["rule"]["when"]) > len(rule["when"]):
            continue
        if previous and any(previous["rule"][k] != rule[k] for k in ("kind", "expected")):
            raise SiteConfigError("当前条件命中了两条冲突规则，请澄清适用范围。")
        selected[key] = entry
    return list(selected.values())


def _result(verdict, expected, actual, **extra):
    """单项断言保留比较双方，报告可以精确说明哪条记录不符。"""
    return {"verdict": verdict, "expected": expected, "actual": actual, **extra}


def _compare(expected, actual, **extra):
    """已取得独立预期及完整实际值时才允许给出通过或失败。"""
    return _result("passed" if expected == actual else "failed", expected, actual, **extra)


def _unknown(reason, actual=None):
    """缺乏足够证据时保留可核对的实际现象。"""
    return _result("undetermined", reason, actual)


def _date_check(field, value, cell):
    """只有明确标为起止日期且两边都可解析时，才按日期范围检查。"""
    try:
        target, actual = date.fromisoformat(value), date.fromisoformat(cell[:10])
    except ValueError:
        return None
    if field.startswith(("起始", "开始", "最早")):
        return actual >= target
    if field.startswith(("截止", "结束", "最晚")):
        return actual <= target
    return None


def _row_check(case, view, baseline, rules):
    """逐行核实时以真实列为单位。可见样本只证明记录存在，不证明任意字段的业务取值。"""
    conditions, rows = case["conditions"], view["rows"]
    columns = {name: case["columns"].get(name, name) for name in conditions}
    policy = {r["field"]: r["kind"] for r in rules if r["kind"] in ("exact", "contains")}
    for label, expected in conditions.items():
        column = columns[label]
        if column not in view["columns"]:
            return _unknown("当前结果没有可对应的列：" + column, view["columns"])
        for number, row in enumerate(rows, 1):
            actual = row.get(column)
            if actual is None or "〔" in actual:
                return _unknown("字段缺失或已脱敏：" + column)
            if expected == actual:
                continue
            mode = policy.get(label, policy.get(column))
            match = _date_check(label, expected, actual)
            if mode == "contains":
                match = expected in actual
            elif mode == "exact" or label in view["choices"] or label in baseline.get("choices", []):
                match = False
            elif match is None and expected not in actual:
                match = False
            if match is None:
                return _unknown("需确认精确匹配还是包含匹配", row)
            if not match:
                return _result("failed", conditions, row, row_number=number, field=column)
    return _result("passed", conditions, rows[0], checked_rows=len(rows))


def _business_checks(rules, view):
    """用独立规则核对存在性、空提示及业务字段，任何一行不符都保留完整的对应行。"""
    checks = []
    for rule in rules:
        kind = rule["kind"]
        if kind in ("empty", "found"):
            checks.append(_compare(kind, "found" if view["rows"] else "empty",
                                   record=view["rows"][0] if view["rows"] else view["notice"],
                                   checked_rows=len(view["rows"])))
        elif kind == "empty_text" and not view["rows"]:
            checks.append(_compare(rule["expected"], view["notice"]))
        elif kind in ("equals", "required"):
            for number, record in enumerate(view["rows"], 1):
                actual = record.get(rule["field"])
                if actual is None or "〔" in actual:
                    checks.append(_unknown("缺少可核对的业务字段：" + rule["field"]))
                    break
                if kind == "required":
                    checks.append(_result("passed" if actual else "failed", "字段不为空", actual,
                                          field=rule["field"], row_number=number, row=record))
                else:
                    checks.append(_compare(rule["expected"], actual, field=rule["field"], row_number=number, row=record))
                if checks[-1]["verdict"] == "failed":
                    break
    return checks


def _detail(case, before, view):
    """用打开详情前同一行的记录标识和实际详情字段做对照。"""
    target = case["conditions"]
    candidates = [r for r in before.get("rows", []) if _matches(r, target)]
    detail = view.get("detail", {})
    if len(candidates) != 1 or not target.keys() <= detail.keys():
        return _unknown("缺少唯一的列表行或详情记录标识", detail)
    if not _matches(detail, target):
        return _result("failed", target, detail)
    fields = set(candidates[0]).intersection(detail) - target.keys()
    if case["field"]:
        fields &= {case["field"]}
    if not fields or any("〔" in v for k in fields for v in (candidates[0][k], detail[k])):
        return _unknown("列表与详情没有可核对的共同业务字段", detail)
    keys = sorted(fields | target.keys())
    return _compare({k: candidates[0][k] for k in keys}, {k: detail[k] for k in keys})


def _evaluate(case, facts, entries):
    """先查实际操作及证据是否充分，再将业务预期与当前结果比较；条件不成立时禁止跳到业务判定。"""
    before, view, baseline = facts["before"], facts["view"], facts["baseline"]
    kind, conditions = case["kind"], case["conditions"]
    if status := facts.get("http_error"):
        return _result("blocked" if status in (401, 403) else "error", "取得本次查询的业务响应", f"HTTP {status}")
    message = view.get("alert") or view.get("notice")
    if message and re.search(r"无权|没有权限|权限不足|拒绝访问|登录后|请登录|access denied|forbidden|unauthori[sz]ed", message, re.I):
        return _result("blocked", "需要有权访问的身份", message)
    if message and re.search(r"查询失败|请求失败|系统错误|服务异常|加载失败|超时|timed? out|server error", message, re.I):
        return _result("error", "取得有效查询响应", message)
    if view.get("alert"):
        return _unknown("需先核实页面警告", message)
    if not view or view.get("partial") or view.get("busy"):
        return _unknown("当前页面未能取得完整、可对应的结果区域")
    if kind == "detail":
        if not facts["fresh"]:
            return _unknown("没有新的详情页面证据", view.get("detail"))
        return _detail(case, before, view)
    if kind == "reset":
        original = baseline.get("fields")
        if not original or before.get("fields") == original or "〔" in _json(original):
            return _unknown("重置前没有可核实的条件变化", view["fields"])
        if original == view["fields"] and facts.get("stale_list"):
            return _unknown("条件已恢复，但列表仍停留在先前的筛选结果", view["fields"])
        return _compare(original, view["fields"])
    if not _matches(facts["submitted"], conditions):
        return _unknown("提交时未核实本场景的全部查询条件", facts["submitted"])
    rules = [entry["rule"] for entry in entries]
    if kind == "pagination":
        if not before.get("page") or not view.get("page") or view["page"] == before["page"]:
            return _unknown("未核实已切换结果页", view.get("page"))
        if not before["fields"] or "〔" in _json(before["fields"]) or not view.get("rows"):
            return _unknown("缺少可核实的翻页条件或新页记录", view.get("page"))
        if facts.get("stale_list"):
            return _unknown("只有页码变化，无法证实列表已切换", view["page"])
        if conditions and view["fields"] == before["fields"]:
            check = _row_check(case, view, baseline, rules)
            if check["verdict"] != "passed":
                return check
        return _compare(before["fields"], view["fields"], page=view["page"], previous_page=before["page"])
    if any(value and key not in conditions and baseline.get("fields", {}).get(key) != value
           for key, value in facts["submitted"].items()):
        return _unknown("实际还提交了计划外的筛选条件", facts["submitted"])
    if any(k in view["fields"] and view["fields"][k] != v for k, v in conditions.items()):
        return _unknown("结果页面显示的条件与实际提交不一致", view["fields"])
    rows = view["rows"]
    if not facts["fresh"]:
        return _unknown("结果与操作前相同且缺少独立的本次回执", rows[:1] or view["notice"])
    if not rows and (not view["notice"] or not view["columns"] or not re.search(
            r"暂无|没有|未找到|未查到|无匹配|无记录|无数据|无结果|查无|共\s*0\s*条|\b(?:no|zero|0) (?:matching |more )?(?:data|results?|records?|items?)\b",
            view["notice"], re.I) and not any(r["rule"]["kind"] == "empty_text" and
                                               r["rule"]["expected"] == view["notice"] for r in entries)):
        return _unknown("未取得本次查询明确的空结果区域", view["notice"])
    expectations = {r["kind"] for r in rules}
    obj = {case["columns"].get(k, k): v for k, v in conditions.items()}
    known = any(_matches(row, obj) for row in baseline.get("rows", []))
    if not rows and "found" not in expectations and "empty" not in expectations:
        if known:
            return _result("failed", {"已知记录": obj}, view["notice"])
        # 提示语的格式约束不能单独证明指定编号本应不存在。
        text_check = next((c for c in _business_checks(rules, view) if c["verdict"] == "failed"), None)
        return text_check or _unknown("没有独立依据证明该条件本应查空", view["notice"])
    row_check = None
    if rows and "empty" not in expectations:
        row_check = _row_check(case, view, baseline, rules)
        if row_check["verdict"] != "passed":
            return row_check
        if kind == "empty":
            return _unknown("该条件实际有匹配项，缺少已知不存在的样本", rows[0])
    checks = _business_checks(rules, view)
    for verdict in ("failed", "undetermined"):
        for check in checks:
            if check["verdict"] == verdict:
                return check
    if kind == "field" and case["field"] not in obj and not any(
            r["kind"] in ("equals", "required") and r["field"] == case["field"] for r in rules):
        return _unknown("缺少该字段的业务预期", rows[0] if rows else view["notice"])
    if checks:
        return {**checks[-1], "checked_rows": len(rows), "record": rows[0] if rows else view["notice"]}
    return row_check or _unknown("没有足够的记录可供核实", view["notice"])


def _facts(case, context, observation, count):
    """对照真实动作序号、标签及页面变化。只保留本次核对所需的脱敏事实供事后补判。"""
    last = context.get("last")
    if not last or last["number"] <= context["start"] or last["number"] != count:
        raise SiteConfigError("请实际执行这个场景的查询、重置、翻页或详情操作，再记录结果。")
    if last["tab"] != observation.get("tab"):
        raise SiteConfigError("页面标签与本次操作不一致，请回到原业务页核对。")
    before, view = last["before"], observation.get("query_view", {})
    baseline = context["baseline"]
    target = {case["columns"].get(k, k): v for k, v in case["conditions"].items()}
    # 起止条件可指向同一日期列。不能丢掉其中一个条件，把仅满足上限的记录当成已知命中。
    sample = None
    if target and len(target) == len(case["conditions"]):
        sample = next((row for row in baseline.get("rows", []) if _matches(row, target)), None)
    render = observation.get("render", {})
    # 翻页和重置需要单独核实列表，不把页码、标题或表单自身变化当成新一页结果。
    unchanged = all(before.get(k) == view.get(k) for k in ("rows", "notice"))
    filtered = any(before.get(k) != baseline.get(k) for k in ("rows", "notice"))
    return {"view": view, "submitted": last["fields"], "action_step": last["step"], "request": last.get("request"),
            "stale_list": unchanged and (case["kind"] == "pagination" or case["kind"] == "reset" and filtered),
            "http_error": render.get("http_status") if render.get("signal") == "http_error" else None,
            "before": {k: v for k, v in before.items() if k in ("fields", "page") or
                       k == "rows" and case["kind"] == "detail"},
            "baseline": {"fields": baseline.get("fields", {}), "choices": baseline.get("choices", []),
                         "rows": [sample] if sample and not baseline.get("partial") else []},
            "fresh": last["verified"] or any(before.get(k) != view.get(k) for k in ("rows", "notice", "detail"))}


def _record_result(store, db, run, index, case, result, *, image=None, reassesses=None):
    """将步骤、判定和有序现场图同时关联。截图失败独立报告，不改变已核实的业务结论。"""
    verdict = result["verdict"]
    detail = f"{case['name']} · {_LABELS[verdict]}"
    if reassesses:
        detail += f"（补判原步骤 {reassesses}）"
    step = store._step(db, run, "read", detail, _utc_now())
    screenshot = None
    photos = result.pop("photos", [])
    if image:
        photos.insert(0, {"caption": "实际页面", "data": image})
    for photo in photos:
        folder = store.db_path.parent / "evidence" / run
        try:
            raw = base64.b64decode(photo["data"], validate=True)
            if not raw.startswith(b"\x89PNG\r\n\x1a\n") or len(raw) > 2_000_000:
                raise ValueError("无效或过大的证据图")
            folder.mkdir(parents=True, exist_ok=True)
            path = folder / f"{step}-{uuid4().hex[:12]}.png"
            path.write_bytes(raw)
            if not screenshot:
                screenshot = str(path.absolute())
            result.setdefault("images", []).append({"caption": photo["caption"], "file": path.name})
        except (OSError, ValueError):
            result["image_note"] = "截图无法保存，保留文字证据。"
    db.execute("""INSERT INTO query_results(run_id,step,scenario,verdict,evidence,screenshot,reassesses)
               VALUES(?,?,?,?,?,?,?)""", (run, step, index, verdict, _json(result), screenshot, reassesses))
    return step


def _proof(case, facts, entries):
    """将本次命中的规则快照和观察事实固定到运行步骤，避免后续修订改写历史。"""
    selected = [] if case["kind"] in ("detail", "reset") else _applicable(entries, case["conditions"])
    if case["kind"] == "pagination":
        selected = [r for r in selected if r["rule"]["kind"] in ("exact", "contains")]
    if facts["view"].get("rows"):
        selected = [r for r in selected if r["rule"]["kind"] != "empty_text"]
    result = _evaluate(case, facts, selected)
    source = {"detail": "打开详情前同一条列表记录", "reset": "开始测试时表单的初始值",
              "pagination": "翻页前实际条件和页码"}.get(case["kind"], "本次实际提交的条件和对应结果行")
    if not facts["view"].get("rows") and facts["baseline"].get("rows") and case["kind"] in ("match", "filter", "field"):
        source = "查询前列表中同条件的已知记录"
    if selected:
        source = "用户明确给出的预期及本次实际条件"
    if request := facts.get("request"):
        result["actions"] = [{"phase": "实际操作", "requests": [request]}]
    return {**result, "conditions": case["conditions"], "action_step": facts["action_step"], "basis": source,
            "rules": selected, "facts": facts}


def _image_values(result):
    """按失败所在行或当前提示限定截图允许展示的文字。"""
    view = result.get("facts", {}).get("view", {})
    if result.get("row_number") and view.get("rows"):
        return list(view["rows"][result["row_number"] - 1].values())
    if view.get("alert"):
        return [view["alert"]]
    if view.get("detail"):
        expected = result.get("expected")
        if isinstance(expected, dict):
            for key, value in view["detail"].items():
                if key in expected and value != expected[key]:
                    return [value]
        return [next(iter(view["detail"].values()))]
    if view.get("rows"):
        return list(view["rows"][0].values())
    value = view.get("alert") or view.get("notice") or result.get("actual")
    return [value] if isinstance(value, str) else []


def _learn_query(db, row, state, plan, case, context, step, result):
    """没有更具体的已学步骤时，从本轮首次通过的查询提炼方法，省略编号、状态值和临时控件引用。"""
    if case["kind"] not in ("match", "filter", "field") or result["verdict"] != "passed":
        return
    if state["reused_method_id"] or knowledge.has_method(db, row["deployment_id"], row["account_id"], plan) or db.execute(
            "SELECT 1 FROM knowledge_checks WHERE source_run=? AND status='verified'", (row["run_id"],)).fetchone():
        return
    actions = json.loads(row["actions"])[max(state["action_start"], context["start"]):]
    if not actions or not any(a["action"] in ("fill", "select", "set_slider") for a in actions):
        return
    query = actions[-1]
    names = list(case["conditions"])
    if any(value in text for value in case["conditions"].values()
           for text in (plan["module"], plan["operation"], *names)):
        return
    knowledge.record_discovery(
        db, run_id=row["run_id"], deployment_id=row["deployment_id"], account_id=row["account_id"],
        module=plan["module"], operation=plan["operation"], status="verified", parameters=names,
        method=f"在{plan['module']}按{'、'.join(names)}筛选，从结果行逐一核对条件。",
        actions=actions, proof=_json(result["actual"]), source_step=step, recorded_at=_utc_now(),
        requests=query.get("requests", ()), request_state=query.get("request_state", "not_observed"))


def _case_result(db, row, observation, plan, case, context, issue, reason):
    """优先保留已核实的失败。工具调用方只能报告无法测量的原因，不能覆盖已有的反例。"""
    if case["kind"] == "access" and not issue:
        raise SiteConfigError("未到达查询页面，只能传 issue 和实际原因，不能判定通过。")
    if issue and (issue not in ("blocked", "error", "undetermined") or not reason):
        raise SiteConfigError("请说明阻塞、执行错误或未判定的实际原因。")
    identified = (not row["account_id"] or row["authenticated"]) and context["identity"] == row["account_id"]
    count = len(json.loads(row["actions"]))
    last = context.get("last", {})
    can_check = (identified and case["kind"] != "access" and count > context["start"]
                 and last.get("number") == count and last["tab"] == observation.get("tab"))
    if can_check or not issue:
        if not identified:
            raise SiteConfigError("当前身份未核实或与计划不一致，请先核实原身份。")
        facts = _facts(case, context, observation, count)
        rules = knowledge.operation_rules(db, row["deployment_id"], row["account_id"],
                                          plan["module"], plan["operation"])
        rules.update(context.get("temporary", {}))
        result = _proof(case, facts, rules.values())
        if not issue or result["verdict"] in ("failed", "blocked", "error"):
            return result
        if result["verdict"] == "undetermined" and issue == "undetermined":
            return {**result, "reason": knowledge.public_text(reason[:400])}
    view = observation.get("query_view", {})
    render = observation.get("render", {})
    result = _result(issue, "请先解除阻碍或补齐证据", knowledge.public_text(reason[:400]),
                     conditions=case["conditions"], basis="执行时的页面和阻塞原因")
    if render.get("signal") == "http_error":
        status = render.get("http_status")
        result.update(verdict="blocked" if status in (401, 403) else "error", http_status=status)
    if message := view.get("alert") or view.get("notice"):
        result["message"] = message
    return result


_CONTROL_NAMES = {"text": "输入框", "textarea": "多行输入框", "number": "数字框", "radio": "单选组",
                  "checkbox": "复选框", "select": "下拉框", "date": "日期框", "button": "按钮", "file": "文件选择框"}


def _form_check(case, observation, context):
    """对比计划控件与当前可见状态。查看按钮时只说明本步骤，后续保存以写入用例为准。"""
    field, requested = case["field"], case.get("control", "")
    expected = f"「{field}」{_CONTROL_NAMES.get(requested, '控件')}可见"
    render, view = observation.get("render", {}), observation.get("query_view", {})
    if render.get("signal") == "http_error":
        status = render.get("http_status")
        return _result("blocked" if status in (401, 403) else "error", expected, f"主文档 HTTP {status}")
    if (render.get("state") != "ready" or view.get("busy") or observation.get("action_pending")
            or any(observation.get(k) for k in ("private_fields_visible", "login_form_active",
                                                "human_verification", "credential_form_visible"))):
        return _result("blocked", expected, "当前页面仍在加载或要求身份验证")
    if context["form_page"] != [observation.get("tab"), observation.get("navigation_key")]:
        return _result("undetermined", expected, "标签页或页面地址已变化，未采用其他页面的控件")
    controls = view.get("form_controls", {})
    current = controls.get(field)
    if not current:
        # 标签无法绑定与控件已消失是两种不同的结果，不从页面无障碍信息缺失推断产品缺陷。
        baseline = context["baseline"].get("form_controls", {}).get(field)
        if baseline and not baseline["ambiguous"] and controls and len(controls) < 60:
            return _result("failed", expected, "计划时可见，本次重读未找到该控件")
        return _result("undetermined", expected, "未定位到可与该标签对应的控件")
    if current.get("ambiguous"):
        return _result("undetermined", expected, "控件重名或状态不明确，无法唯一核实")
    kind = current["type"]
    actual = _CONTROL_NAMES.get(kind, "控件") + "可见"
    if requested and requested != kind:
        return _result("failed", expected, actual)
    if current.get("disabled"):
        actual += "，已禁用"
    elif current.get("readonly"):
        actual += "，只读"
    elif kind == "button":
        actual += "，未禁用，本步骤仅查看"
    if kind == "button":
        return _result("passed", expected, actual)
    verdict = "passed"
    require_value = current.get("required") and not current.get("disabled")
    if require_value:
        expected += "，页面标为必填，需有值"
    if kind in ("radio", "select", "checkbox"):
        actual += f"，{current['options']} 个选项，已选 {current['selected']} 项"
        if kind == "radio":
            expected += "，单选互斥"
            if current["selected"] > 1:
                verdict = "failed"
    else:
        actual += "，已回填" if current.get("filled") else "，当前为空"
    if kind == "date" and current.get("filled"):
        expected += "，回填日期有效"
        valid = current.get("date_valid")
        if valid is None:
            verdict, actual = "undetermined", actual + "，格式不足以核实日期"
        elif not valid:
            verdict, actual = "failed", actual + "，日期不存在"
        else:
            actual += "，日历日期有效"
    if require_value and not current.get("filled"):
        verdict, actual = "failed", actual + "，缺少必填值"
    if current.get("invalid"):
        expected += "，通过页面已有约束"
        verdict, actual = "failed", actual + "，控件处于无效状态"
    return _result(verdict, expected, actual)


def _record_form(store, row, observation, plan, context, index, capture, screenshot):
    """一轮只读观察可以支持多条检查，逐条记录依据。只补未执行项，不把多次核对冒充多次导航。"""
    run = row["run_id"]
    if (row["account_id"] and not row["authenticated"]) or context["identity"] != row["account_id"]:
        raise SiteConfigError("当前身份与登记表单时不一致，请先核实原身份。")
    with store._transaction(mode="ro") as db:
        previous = {r[0] for r in db.execute("SELECT scenario FROM query_results WHERE run_id=? AND reassesses IS NULL", (run,))}
    for number, case in enumerate(plan["scenarios"], 1):
        if number in previous or index is not None and number != index:
            continue
        result = _form_check(case, observation, context)
        result.update(basis="当前页面可见控件、回填状态与控件自身约束", conditions={})
        if capture or result["verdict"] in ("failed", "error", "blocked"):
            if picture := screenshot(field=case["field"]):
                result["photos"] = [picture]
            else:
                result["image_note"] = "无法安全隔离当前字段，仅保留脱敏控件状态。"
        with store._transaction() as db:
            _record_result(store, db, run, number, case, result)
    with store._transaction(mode="ro") as db:
        report = test_report(db, run)
    message = ("继续用 check_test 核对剩余项目。" if report["pending"]
               else "表单各项检查已记录，请直接 finish_tests。")
    return {"run_id": run, "status": "running", "test": report, "observation": observation, "reason": message}


def record_case(store, row, observation, index, issue, reason, capture, screenshot):
    """逐次核对真实查询，表单未指定序号时共用一次实时读取。重试已记录项不重复取证。"""
    run = row["run_id"]
    with store._transaction() as db:
        state = _test_state(db, run)
        plan, context = json.loads(state["test_plan"]), _context(state)
        form = "form_page" in context
        if not (form and index is None) and (type(index) is not int or not 1 <= index <= len(plan.get("scenarios", []))):
            raise SiteConfigError("请先登记测试计划，再传入从 1 开始的场景序号 scenario。")
    if form:
        return _record_form(store, row, observation, plan, context, index, capture, screenshot)
    with store._transaction(mode="ro") as db:
        case = plan["scenarios"][index - 1]
        if db.execute("SELECT 1 FROM query_results WHERE run_id=? AND scenario=?", (run, index)).fetchone():
            return {"run_id": run, "status": "running", "test": test_report(db, run), "observation": observation}
        result = _case_result(db, row, observation, plan, case, context, issue, reason)
    image = None
    if capture or result["verdict"] in ("failed", "error", "blocked"):
        image = screenshot([result["message"]] if result.get("message") else _image_values(result))
        if not image:
            result["image_note"] = "无法安全截取对应的页面区域，已保留文字证据。"
    with store._transaction() as db:
        step = _record_result(store, db, run, index, case, result, image=image)
        _learn_query(db, row, state, plan, case, context, step, result)
        # 不覆盖在读取证据期间刚补充的本次规则。
        context = _context(_test_state(db, run))
        context["start"] = len(json.loads(row["actions"]))
        _save_context(db, run, context)
        report = test_report(db, run)
    next_step = ("请核对剩余独立场景。" if report["pending"] else "计划内场景已全部记录，请直接用 finish_tests 汇总。")
    return {"run_id": run, "status": "running", "test": report, "observation": observation,
            "reason": f"场景 {index} 已记录为{_LABELS[result['verdict']]}，勿重复提交。{next_step}"}


def verify_rule_scope(db, run, module, operation):
    """已有测试计划时，规则只能归入该计划的操作，不接受本轮页面上别的业务目标。"""
    state = db.execute("SELECT test_plan FROM exploration_runs WHERE run_id=?", (run,)).fetchone()
    if state and state["test_plan"]:
        plan = json.loads(state["test_plan"])
        if plan and not knowledge.same_operation(plan, {"module": module, "operation": operation}):
            raise SiteConfigError("预期须属于该运行的模块和操作，请核对原计划。")


def apply_rule(store, db, run, module, operation, entry, *, temporary=False, recheck_step=None):
    """仅本次规则绑定当前运行。补充判定只用原步骤的事实，不重新访问页面，不替换原结论。"""
    state = _test_state(db, run)
    plan = json.loads(state["test_plan"])
    group = knowledge.rule_group(entry["rule"])
    if temporary and recheck_step is None:
        if db.execute("SELECT finished_at FROM runs WHERE run_id=?", (run,)).fetchone()[0]:
            raise SiteConfigError("本次运行已结束，请指定需要补判的原步骤。")
        context = _context(state)
        identity = db.execute("SELECT account_id FROM browser_tasks WHERE run_id=?", (run,)).fetchone()[0]
        scope = [module, operation, identity]
        if context.get("scope", scope) != scope:
            raise SiteConfigError("仅本次的规则不能跨操作或身份复用。")
        if group in context.get("temporary", {}) and context["temporary"][group]["rule"] != entry["rule"]:
            raise SiteConfigError("与本次已经指定的预期冲突，请核对适用条件。")
        context["scope"] = scope
        context.setdefault("temporary", {})[group] = entry
        _save_context(db, run, context)
    if recheck_step is None:
        return None
    old = db.execute("""SELECT * FROM query_results WHERE run_id=? AND step=? AND reassesses IS NULL""",
                     (run, recheck_step)).fetchone()
    if not old:
        raise SiteConfigError("请指定原场景的结果步骤号。")
    case = plan["scenarios"][old["scenario"] - 1]
    proof = json.loads(old["evidence"])
    if not _applicable([entry], case["conditions"]):
        raise SiteConfigError("该规则的适用条件与原场景不一致。")
    if not proof.get("facts") or case["kind"] in ("detail", "reset", "pagination"):
        return {"verdict": "undetermined", "reason": "原步骤缺少可核实的结果，请重新查询。"}
    previous = db.execute("""SELECT evidence FROM query_results WHERE run_id=? AND reassesses=?
                          ORDER BY step DESC LIMIT 1""", (run, recheck_step)).fetchone()
    latest = json.loads(previous[0]) if previous else proof
    rules = {knowledge.rule_group(r["rule"]): r for r in latest["rules"] if r["scope"] != "temporary" or not previous}
    rules[group] = entry
    result = _proof(case, proof["facts"], rules.values())
    if entry not in result["rules"]:
        raise SiteConfigError("本条预期不适用于当时的结果，请核对场景和规则。")
    if result["verdict"] == "undetermined":
        result["reason"] = "原证据不足以得出新结论，需要重新查询或补充独立依据。"
    if result["verdict"] in ("failed", "error", "blocked"):
        result["image_note"] = ("补判使用原步骤留存的截图和文字，未重访页面。" if old["screenshot"]
                                else "原步骤未保存截图，补判仅依据当时的文字证据，未重访页面。")
    # 补判只引用原现场。避免为每次修订再保存同一批结果行。
    result.pop("facts")
    step = _record_result(store, db, run, old["scenario"], case, result, reassesses=recheck_step)
    return {"step": step, "reassesses": recheck_step, **result}
