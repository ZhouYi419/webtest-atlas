"""按已选真实表单规划修改、取消、边界和文件检查，不接受任意脚本、地址或本机文件名。"""

from datetime import date, timedelta
from decimal import Decimal, InvalidOperation
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from .form_controls import date_sample, display_type
from .functional_dom import button
from .functional_rules import constrained
from .site_config import SiteConfigError


class FunctionalSpec(BaseModel):
    """模块和操作来自用户意图。字段、排除项和按钮来自当前页面。权限单独由本机卡确定。"""

    model_config = ConfigDict(extra="forbid", strict=True)
    module: str = Field(min_length=1, max_length=80)
    operation: str = Field(default="功能测试", min_length=1, max_length=80)
    depth: Literal["quick", "standard", "deep"] = "standard"
    fields: list[str] = Field(default_factory=list, max_length=30)
    exclude: list[str] = Field(default_factory=list, max_length=30)
    submit: str = Field(default="", max_length=80)
    checks: list[Literal["display", "edit", "cancel", "validation", "upload", "linkage"]] = Field(
        default_factory=list, max_length=6)
    conversation: bool = False
    autosave: bool = False
    restore_run_id: str | None = Field(default=None, pattern=r"^[a-f0-9]{8}-(?:[a-f0-9]{4}-){3}[a-f0-9]{12}$")


DEPTH = {"quick": "快速", "standard": "标准", "deep": "深度"}
STATES = {"display": "展示与当前约束", "edit": "修改并重新读取", "cancel": "取消后保留原值",
          "required": "必填为空", "too_long": "超过长度上限", "too_short": "低于长度下限",
          "below": "低于下限", "above": "高于上限", "min": "下限值", "max": "上限值",
          "symbols": "中英文与特殊字符", "spaces": "首尾空格", "upload": "上传、替换及重新读取",
          "file_type": "拒绝不支持的文件类型", "file_size": "文件大小超限", "dimensions": "图片尺寸超限",
          "chat": "同一会话的两轮记忆", "linkage": "切换后核对关联字段", "repeat": "连续切换并核实最终状态",
          "combination": "组合修改后一次保存并重读"}
NEGATIVE = frozenset({"required", "too_short", "too_long", "below", "above", "file_type", "file_size", "dimensions"})


def _case(item, check, why=""):
    """公开计划只保存标识和预期依据，临时样本留在真实执行阶段。"""
    control = display_type(item["type"]) if check == "display" else item["type"]
    return {"kind": "function", "name": f"{item['label']} · {STATES[check]}", "field": item["label"],
            "control": control, "check": check, "conditions": {}, "blocked": why}


def _bounds(item):
    """依据 HTML 上下限或文件约束生成相邻反例，缺少独立声明时不自定业务规则。"""
    if item["type"] == "file":
        if item["accept"]:
            yield "file_type"
        if item["maxBytes"].isdigit():
            yield "file_size"
        if item["maxWidth"].isdigit() or item["maxHeight"].isdigit():
            yield "dimensions"
        return
    if item["required"] and item["type"] not in {"radio", "checkbox", "select"}:
        yield "required"
    # 文本实现的日期框可能按格式限长，日期样本应验证日期区间，不能当作长度反例提交。
    if item["type"] != "date":
        if 0 <= item["maxLength"] < 4096:
            yield "too_long"
        if 1 < item["minLength"] <= 4096:
            yield "too_short"
    if item["type"] in {"number", "date"}:
        if item["min"]:
            yield "below"
        if item["max"]:
            yield "above"


def design_cases(group, spec, remaining=30, *, rules=None):
    """先保留主链路，再选取消、边界、选项联动和深度组合。任何裁剪都留在未覆盖清单。"""
    selections = set(spec["fields"])
    requested = set(spec["checks"])
    cases, critical, extra, omitted = [], [], [], []
    cancel = button(group, "cancel")
    auto = spec["autosave"] or group["autosave"]
    items = group["controls"]
    for label, item in items.items():
        item = constrained(item, (rules or {}).get(label, {}))
        kind = item["type"]
        if (label in spec["exclude"] or selections and label not in selections
                or item.get("search") or kind == "button" and label != group["submit"]):
            continue
        if (not requested or "display" in requested) and not spec["conversation"]:
            cases.append(_case(item, "display"))
        if kind == "button":
            continue
        if item["disabled"] or item["readonly"] or item["ambiguous"]:
            omitted.append(label + "无法安全编辑（只读、禁用、重名或状态不明）")
            continue
        if spec["conversation"]:
            if kind in ("text", "textarea") and group["submit"]:
                critical.append(_case(item, "chat"))
            continue
        if not group["submit"] and not auto:
            omitted.append(label + "缺少唯一保存入口或自动保存依据")
            continue
        if kind == "file":
            reason = "" if group.get("attachment", {}).get("label") == label else "没有可核实、可原样恢复的附件。"
            if not requested or "upload" in requested:
                critical.append(_case(item, "upload", reason))
            # 可单独要求取消或文件边界。限定范围时不顺带替换合法文件。
            if spec["depth"] != "quick" or requested:
                if "validation" in requested or not requested and not reason:
                    extra.extend(_case(item, k, reason) for k in _bounds(item))
                if cancel and not auto and ("cancel" in requested or not requested and not reason):
                    extra.append(_case(item, "cancel", reason))
            continue
        choice = kind in {"select", "checkbox", "radio"}
        edit = not requested or "edit" in requested
        linkage = choice and (spec["depth"] != "quick" or bool(requested)) and (not requested or "linkage" in requested)
        if edit:
            case = _case(item, "edit")
            if auto and linkage:
                # 一次切换就会真实落库。联动与回读共用这次动作，不为多记一条用例重发。
                case.update(linkage=True, name=label + " · 自动保存、联动及重新读取")
            critical.append(case)
        if spec["depth"] != "quick" or requested:
            if cancel and not auto and (not requested or "cancel" in requested):
                extra.append(_case(item, "cancel"))
            if not requested or "validation" in requested:
                extra.extend(_case(item, k) for k in _bounds(item))
            if linkage and not (auto and edit):
                extra.append(_case(item, "linkage"))
        if spec["depth"] == "deep" and (not requested or "edit" in requested):
            if kind in {"text", "textarea"}:
                extra.extend(_case(item, k) for k in ("symbols", "spaces"))
            if kind in ("number", "date"):
                extra.extend(_case(item, k) for k in ("min", "max") if item[k])
            if choice and not auto:
                extra.append(_case(item, "repeat"))
    if spec["conversation"] and len(critical) != 1:
        raise SiteConfigError("请指定一个真实对话输入框及发送按钮。禁止用任意表单代发消息。")
    if spec["depth"] == "deep" and not auto:
        # 只对本次选中的两个可恢复字段做一次组合。自动保存间没有共同提交边界。
        editable = [c["field"] for c in critical if c["check"] == "edit" and c["control"] in
                    {"text", "textarea", "number", "date", "select", "checkbox", "radio"}]
        if len(editable) >= 2:
            first, other = editable[:2]
            pair = _case(items[first], "combination")
            pair.update(other=other, name=f"{first}、{other} · {STATES['combination']}",
                        other_constraints=(rules or {}).get(other, {}))
            extra.insert(0, pair)
    if "cancel" in requested and (not cancel or auto):
        omitted.append("没有可核实的取消入口，不能用刷新替代取消。")
    if not cases and not critical and not extra:
        raise SiteConfigError("当前范围中未找到可核实的测试点，请检查字段、提交方式或标记访问阻塞。")
    # 预算不足时优先验证实际业务能力，不能让大量展示项挤掉主路径。
    ordered = cases + critical + extra if len(cases + critical) <= remaining else critical + cases + extra
    for case in ordered:
        if (constraints := (rules or {}).get(case["field"])) and case["check"] not in ("display", "chat"):
            case["constraints"] = constraints
    omitted.extend(c["name"] for c in ordered[remaining:])
    return {"module": spec["module"], "operation": spec["operation"], "depth": spec["depth"],
            "omitted": omitted, "scenarios": ordered[:remaining]}


def _number(item, check, marker):
    """从声明区间和本轮标识产生合成数，避免通过原值加一推算敏感数据。"""
    start = Decimal(item["min"] or 0)
    limit = Decimal(item["max"]) if item["max"] else None
    step = Decimal("0.01" if item["step"] == "any" else item["step"] or 1)
    current = Decimal(item["value"] or start)
    if not all(n.is_finite() and -20 <= n.adjusted() <= 20 for n in (current, start, limit or start, step)) or step <= 0:
        raise ValueError("页面的数字约束不明确")
    if check in {"below", "min"}:
        result = start - step if check == "below" else start
    elif check in {"above", "max"}:
        result = limit + step if check == "above" else limit
    else:
        if not item["min"] and limit is not None and limit < start:
            start = limit - step * 10
        choices = [start + step * n for n in range(1, 11)] + [start]
        safe = [value for value in choices if value != current and (limit is None or value <= limit)]
        if not safe:
            raise ValueError("无可区分的合法数值")
        result = safe[int(marker or "0", 16) % len(safe)]
    return format(result, "f")


def _date(item, check, marker):
    """按日历和页面区间生成合成日期，不公开原有的个人日期。"""
    template = item["value"]
    if check in {"below", "min"}:
        return date_sample(date.fromisoformat(item["min"]) - timedelta(days=int(check == "below")), template)
    if check in {"above", "max"}:
        return date_sample(date.fromisoformat(item["max"]) + timedelta(days=int(check == "above")), template)
    lower = date.fromisoformat(item["min"] or "2000-01-01")
    upper = date.fromisoformat(item["max"]) if item["max"] else lower + timedelta(days=360)
    if not item["min"] and upper < lower:
        lower = upper - timedelta(days=360)
    if upper < lower:
        raise ValueError("无可区分的合法日期")
    result = lower + timedelta(days=int(marker or "0", 16) % ((upper-lower).days+1))
    if date_sample(result, template) == template:
        result = lower if result != lower else upper
    return date_sample(result, template)


def sample(item, check, marker):
    """生成与原值可区分的合成输入；不根据用户隐私生成文本，不向模型回传原值。"""
    kind = item["type"]
    current = item["value"]
    if check == "required":
        return ""
    try:
        if kind == "number":
            return _number(item, check, marker)
        if kind == "date":
            return _date(item, check, marker)
        if kind == "checkbox":
            return not current
        if kind in {"radio", "select"}:
            choices = [c["value"] for c in item["choices"] if not c["disabled"] and c["value"]]
            if not current and not item["multiple"]:
                raise ValueError("无法用同样的控件恢复未选状态")
            if len(choices) != len(set(choices)) or any(value not in choices for value in current):
                raise ValueError("选项重复或无法恢复")
            other = next(value for value in choices if value not in current)
            return current + [other] if item["multiple"] else [other]
    except (ValueError, InvalidOperation, StopIteration, OverflowError) as exc:
        raise SiteConfigError("页面缺少可区分且能还原的候选值。") from exc
    if check == "too_long":
        return "A" * (item["maxLength"] + 1)
    if check == "too_short":
        return "A" * (item["minLength"] - 1)
    if kind == "email":
        return f"atlas-{marker}@example.invalid"
    if kind not in {"text", "textarea"} or item["minLength"] > 4096:
        raise SiteConfigError("该字段没有已确认的安全测试样本。")
    text = {"symbols": "试验🌱_A-1", "spaces": "  Atlas  "}.get(check, "Atlas" + marker)
    return text.ljust(max(0, item["minLength"]), "A")[:item["maxLength"] if item["maxLength"] >= 0 else 4096]
