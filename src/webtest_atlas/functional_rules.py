"""按部署、身份和真实对象选用已确认规则。历史只复用方法和要求，所有结论重新执行。"""

import json
import re

from . import query_knowledge as knowledge
from . import query_testing as testing
from .site_config import SiteConfigError
from .store import _utc_now


def _relevant(rule, item):
    """过滤与控件语义无关的规则。查询匹配、空列表等预期不能当作表单断言。"""
    kind = rule["kind"]
    control = item["type"]
    if kind == "required":
        return control in ("text", "textarea", "number", "date", "email")
    if kind in {"min_length", "max_length"}:
        return control in ("text", "textarea") and int(rule["expected"]) <= 4096
    if kind in {"minimum", "maximum"}:
        date = bool(re.fullmatch(r"\d{4}-\d{2}-\d{2}", rule["expected"]))
        return control == ("date" if date else "number")
    return kind == "max_bytes" and control == "file"


def resolve(db, state, task, spec, group):
    """仅使用同一部署与身份的规则。按本次临时、本次明确、历史确认依次选用，页面声明作为缺省值。"""
    module, operation = spec["module"], spec["operation"]
    context = testing._context(state)
    scope = [module, operation, task["account_id"]]
    if context.get("scope", scope) != scope:
        raise SiteConfigError("本次指定的规则与当前身份、模块或操作不一致。")
    rules = knowledge.operation_rules(db, task["deployment_id"], task["account_id"], module, operation)
    selected = {}
    for source, entries in (
        ("本次指定", context.get("temporary", {}).values()),
        ("本次确认", [r for r in rules.values() if r["source_run"] == task["run_id"]]),
        ("已确认规则", [r for r in rules.values() if r["source_run"] != task["run_id"]]),
    ):
        for entry in testing._applicable(entries, group["object_ids"]):
            rule = entry["rule"]
            field, kind = rule["field"], rule["kind"]
            item = group["controls"].get(field)
            if not item or not _relevant(rule, item):
                continue
            key = knowledge.FUNCTION_LIMITS.get(kind, "required")
            value = True if kind == "required" else rule["expected"]
            if key in {"minLength", "maxLength"}:
                value = int(value)
            selected.setdefault(field, {}).setdefault(key, {
                "value": value, "source": source, "step": entry["source_step"], "run": entry["source_run"]})
    return selected


def constrained(item, rules):
    """只覆盖样本生成所需限制，原生控件状态与授权前备份保持不变。"""
    return {**item, **{k: rule["value"] for k, rule in rules.items()}}


def basis(case, default):
    """为用例列出实际参与样本选择的约束及其来源，不把原用户消息、原值或登录上下文放入证据。"""
    labels = {"minLength": "最少字符", "maxLength": "最多字符", "min": "下限", "max": "上限",
              "maxBytes": "最多字节", "required": "必填"}
    details = []
    for key, entry in case.get("constraints", {}).items():
        label = labels[key] + ("" if key == "required" else " " + str(entry["value"]))
        source = entry["source"]
        if source == "已确认规则":
            source += " " + entry["run"]
        details.append(f"{label}（{source}，步骤 {entry['step']}）")
    return "，".join(details) if details else default


def learn(db, task, case, result, step):
    """仅从实际保存、独立回读、恢复均成功的动作提炼方法。省去请求参数、样本、对象编号及登录动作。"""
    if (case["check"] not in {"edit", "upload", "chat"} or result["verdict"] != "passed"
            or result["recovery"] != ("residue" if case["check"] == "chat" else "restored")
            or any(a.get("error") or a.get("blocked") or a.get("pending") for a in result.get("actions", []))):
        return
    run = task["run_id"]
    state = testing._test_state(db, run)
    plan = json.loads(state["test_plan"])
    if knowledge.has_method(db, task["deployment_id"], task["account_id"], plan):
        return
    actions = [a for a in json.loads(task["actions"])[state["action_start"]:]
               if a.get("action") in ("hover", "click") and a.get("name") and
               a.get("role") in ("tab", "link", "button", "menuitem", "img")]
    verb = {"edit": "修改", "upload": "替换可恢复的附件", "chat": "发送两轮合成消息"}[case["check"]]
    method = f"进入{plan['module']}，按当前页面核对「{case['field']}」和授权范围，{verb}。"
    if case["check"] == "chat":
        method += "对照新增回复和两轮业务会话标识。"
    else:
        method += "重新进入同一对象核对目标和相邻字段，核实版本后恢复并再次读取。"
    requests = [{"method": r["method"], "path_template": r["path"], "status": r["status"]}
                for a in result["actions"] if a["phase"] == "测试" for r in a.get("requests", [])
                if 200 <= r.get("status", 0) < 300]
    knowledge.record_discovery(db, run_id=run, deployment_id=task["deployment_id"], account_id=task["account_id"],
        module=plan["module"], operation=plan["operation"], status="verified", parameters=[case["field"]],
        method=method, actions=actions, proof=result["actual"], source_step=step, recorded_at=_utc_now(),
        requests=requests, request_state="verified" if requests else "not_observed")
