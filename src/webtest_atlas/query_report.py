"""仅用原运行的步骤和断言生成中文测试报告。结案与历史回查采用相同的证据。"""

import re
from pathlib import PureWindowsPath

from .query_knowledge import public_text


VERDICT_LABELS = {"passed": "通过", "failed": "断言失败", "blocked": "阻塞", "undetermined": "未判定", "error": "执行错误"}
_ACTIONS = {"click": "点击", "press": "按键操作", "fill": "填写", "select": "选择", "hover": "悬停",
            "submit_login": "提交登录", "send_code": "请求发码", "resend_code": "重新发码",
            "back": "返回", "select_tab": "切换标签页", "reopen_entry": "重新打开入口",
            "set_slider": "调整滑块", "scroll": "滚动页面"}
_STEPS = {"已打开入口": "打开入口", "已选定登录方式和身份": "选定登录方式", "已核对受保护页面": "核实登录"}
_GOALS = {"match": "查询匹配记录", "empty": "检查空结果", "filter": "核对筛选结果", "field": "核对字段",
          "pagination": "核对翻页前后的条件", "reset": "核对重置结果", "detail": "核对列表和详情",
          "access": "检查页面访问", "form": "查看资料项"}
_PRIVATE = re.compile(
    r"账号|帐号|账户|帐户|用户名|密码|口令|验证码|密钥|令牌|昵称|姓名|性别|生日|出生|住址|地址|邮箱|手机|电话|证件|身份证|银行卡|"
    r"account|user.?name|password|passcode|token|cookie|nickname|gender|birthday|e-?mail|phone|mobile", re.I)
_MARKUP = str.maketrans({"<": "＜", ">": "＞", "|": "｜", "*": "＊", "_": "＿", "[": "［", "]": "］",
                        chr(96): "｀", "\\": "＼", "~": "～"})


def summary_text(report):
    """只统计原判。未完成的用例单列，避免把运行结束误认为全部通过。"""
    counts = report["counts"]
    labels = [f"{label} {counts[key]} 项" for key, label in VERDICT_LABELS.items() if counts.get(key)]
    if report["pending"]:
        labels.append(f"未完成 {report['pending']} 项")
    return "，".join(labels) or "尚无已执行场景"


def _text(value, limit=64):
    """遮盖凭据并将外部文字限制在单行，网页中的 Markdown 和换行不能伪造报告段落。"""
    value = " ".join(public_text(str(value)).split()).translate(_MARKUP)
    return value if len(value) <= limit else value[:limit] + "…"


def _value(value, field="", *, focus=()):
    """只展示结构化结果中的小段对照值。历史表格也要根据字段名隐藏个人资料。"""
    if isinstance(value, dict):
        # 列多时优先保留错误字段和筛选条件，防止截掉实际不符的值。
        keys = sorted(value, key=lambda k: (k != field, k not in focus))
        pairs = [f"{_text(k, 16)}={_value(value[k], k)}" for k in keys[:4]]
        return _text("、".join(pairs) + ("等" if len(value) > 4 else ""), 90) or "无条件"
    if _PRIVATE.search(field):
        return "已隐藏"
    if isinstance(value, list):
        if value and isinstance(value[0], str):
            return "可见列为" + "、".join(_text(k, 16) for k in value[:5])
        return _value(value[0], focus=focus) if value else "没有记录"
    if value is None:
        return "未取得结果"
    if isinstance(value, str) and _PRIVATE.search(value):
        return "含私密信息，已隐藏"
    return {"found": "有匹配记录", "empty": "无匹配记录", "": "空"}.get(value, _text(value))


def _action(detail):
    """只从已执行动作取路径。只读补读只保留固定原因，不回放原文、账号或地址。"""
    if retry := re.match(r"已打开入口，首次[\u4e00-\u9fff]+（(ERR_[A-Z_]{2,36})），只读重试一次", detail):
        return f"打开入口（{retry[1]}，只读重试一次）"
    if retry := re.match(r"(?:菜单切换|打开入口)遇到(ERR_[A-Z_]{2,36}|HTTP 5\d\d|主区持续未加载)，只读重进一次", detail):
        return f"只读重进一次（{retry[1]}）"
    for prefix, label in _STEPS.items():
        if detail.startswith(prefix):
            return label
    action, *parts = detail.split(" · ")
    if action not in _ACTIONS:
        return ""
    label = _ACTIONS[action]
    if len(parts) < 2 or parts[1].startswith("请求") or action in ("submit_login", "send_code", "resend_code"):
        return label + ("图片" if parts and parts[0] == "img" else "")
    role, name = parts[:2]
    if role == "checkbox" and "协议" in name:
        return label + ("登录协议选框" if "登录" in name else "协议选框")
    if role == "tab" and name in {"密码登录", "账号密码登录", "验证码登录", "短信登录", "手机登录"}:
        return label + f"「{name}」标签"
    if role == "menuitem":
        name = name.removeprefix("user ").strip()
    if "头像" in name or "avatar" in name.lower():
        return label + "头像"
    if role == "img":
        return label + "图片"
    if _PRIVATE.search(name) or public_text(name) != name:
        return label + "控件"
    return f"{label}「{_text(name, 20)}」"


def _waits(steps):
    """连续观察合并为一次。每次实际动作隔开前后等待，旧记录缺少结束信号时只说明所见。"""
    pending, completed, observed = [], [], []
    for step in steps:
        seq, detail = step["seq"], step["detail"]
        if detail.startswith(("本次操作仍在处理", "等待页面 ", "本次操作等待计时已达", "等待页面已达")):
            pending.append(seq)
        elif detail.startswith("等待结束，") or re.fullmatch(r"等待约 \d+ 秒后已读到页面内容。", detail):
            completed.append(f"{pending[0]}–{seq}" if pending else str(seq))
            pending = []
        elif pending and not detail.startswith("主文档 HTTP "):
            observed.append(pending)
            pending = []
    if pending:
        observed.append(pending)
    spans = [f"{group[0]}–{group[-1]}" if len(group) > 1 else str(group[0]) for group in observed]
    notes = []
    for ranges, label in ((completed, "等待结束"), (spans, "曾观察到处理中")):
        if ranges:
            refs = "、".join(ranges[:4]) + (f" 等 {len(ranges)} 处" if len(ranges) > 4 else "")
            notes.append(f"步骤 {refs} {label}")
    return "，".join(notes)


def _observed(steps):
    """按原步骤号提取动作和独立异常，不将主文档状态归到查询请求上。"""
    actions, documents, requests = {}, {}, {}
    for step in steps:
        seq, detail = step["seq"], step["detail"]
        if action := _action(detail):
            actions[seq] = action
            # 只取执行端已确认与动作关联的请求。登录提交另有记录格式，不能推作业务查询。
            if status := re.search(r" · 请求 [A-Z]+ \S+ · HTTP ([45]\d\d)$", detail):
                requests[seq] = f"步骤 {seq} {action}，请求返回 HTTP {status[1]}"
        if status := re.match(r"主文档 HTTP ([45]\d\d)", detail):
            state = next((s for s in ("页面仍可交互", "导航可操作，主区尚未出现", "页面仍有可读内容", "页面返回错误") if s in detail), "")
            documents.setdefault((status[1], state), f"步骤 {seq} 主文档 HTTP {status[1]}" + ("，" + state if state else ""))
    return actions, documents, requests


def _basis(case):
    """用原断言的依据和规则版本说明预期来源，省略用户原话及规则中的账号上下文。"""
    rules = case.get("rules", [])
    revisions = [str(rule["revision"]) for rule in rules if rule.get("revision") and rule.get("scope") != "temporary"]
    sources = ["第 " + "、".join(dict.fromkeys(revisions)) + " 版"] if revisions else []
    if any(rule.get("scope") == "temporary" for rule in rules):
        sources.append("仅本次有效")
    if sources:
        return "用户预期，" + "、".join(sources)
    return _text(case.get("basis") or "", 36)


def _comparison(case):
    """以原判定的比较双方为准，保留出错行和字段，缺乏预期时把原因与实际观察分开。"""
    field = case.get("field", "")
    expected, actual = case.get("expected"), case.get("actual")
    if case["kind"] == "form":
        # 表单判定器只返回控件类型、回填与选择状态等说明，绝不从表单原值拼接证据。
        return _text(expected), _text(actual)
    focus = case.get("conditions", {})
    if case["verdict"] == "undetermined":
        return "", f"{_value(actual, field, focus=focus)}。未判定原因　{_text(expected)}"
    if case.get("previous_page") and case.get("page"):
        return f"翻页后条件仍为{_value(expected)}", (
            f"{_text(case['previous_page'])} → {_text(case['page'])}，条件为{_value(actual)}")
    prefix = ""
    if number := case.get("row_number"):
        prefix = f"第 {number} 行" + (f"「{_text(field, 20)}」" if field else "") + "，"
    elif (count := case.get("checked_rows")) is not None:
        prefix = f"核对 {count} 行，"
    result = prefix + _value(actual, field, focus=focus)
    if record := case.get("row") or case.get("record"):
        result += "（" + _value(record, field, focus=focus) + "）"
    return _value(expected, field, focus=focus), result


def _request_description(request):
    """用实际关联请求说明状态码、耗时和流式结束证据，缺失项不猜测。"""
    parts = [f"{request['method']} {request['path']}"]
    if "status" in request:
        parts.append(f"HTTP {request['status']}")
    if "state" in request:
        parts.append(request["state"])
    if request.get("expected_rejection"):
        parts.append("按预期拒绝不合规输入")
    elif request.get("rejected"):
        parts.append("业务拒绝")
    if "first_chunk_ms" in request:
        parts.append(f"首段 {request['first_chunk_ms']} 毫秒")
    if "duration_ms" in request:
        parts.append(f"总计 {request['duration_ms']} 毫秒")
    if request.get("timing_source") or request.get("timing_note"):
        parts.append(request.get("timing_source") or request["timing_note"])
    if request.get("stream"):
        parts.append(request["stream"])
    return " · ".join(parts)


def evidence_rows(case):
    """文字和本机卡使用同一条取证顺序，阶段、时间、业务标识、控制台与结果分开。"""
    rows = []
    sessions = [tuple(pair) for pair in case.get("sessions", [])]
    if sessions:
        rows.extend(dict.fromkeys(sessions))
    if case.get("identifier_note"):
        rows.append(("标识", case["identifier_note"]))
    if case.get("sample"):
        rows.append(("输入", case["sample"]))
    if case.get("path"):
        rows.append(("操作", " → ".join(case["path"])))
    if case.get("object_ids"):
        rows.extend(case["object_ids"].items())
    if case.get("object_note"):
        rows.append(("对象", case["object_note"]))
    for action in case.get("actions", []):
        phase = f"第 {action['turn']} 轮" if action.get("turn") else action["phase"]
        if action.get("at"):
            rows.append((phase, action["at"]))
        for req in action.get("requests", []):
            rows.append(("请求", _request_description(req)))
            rows.extend(("发送参数", f"{k}={v}") for k, v in req.get("sent_identifiers", {}).items()
                        if req.get("identifiers", {}).get(k) != v)
            rows.extend(pair for pair in req.get("identifiers", {}).items()
                        if len(set(sessions)) != 1 or pair not in sessions)
            if req.get("body_note"):
                rows.append(("响应", req["body_note"]))
        if action.get("answer"):
            rows.append(("回复", action["answer"]))
        if action.get("notice"):
            rows.append(("提示", action["notice"]))
        if action.get("preview"):
            rows.append(("预览", action["preview"]))
        for item in action.get("observed_errors", []):
            rows.append(("同期观察", item))
    if case.get("document_status", 0) >= 400:
        rows.append(("回读文档", f"HTTP {case['document_status']}，不能据此判定业务请求"))
    if case.get("recovery_note"):
        rows.append(("恢复", case["recovery_note"]))
    return rows


def overview(report, steps):
    """按本次执行事实汇总范围、路径、明确问题、残留和未覆盖。禁止用通过的展示项代替业务通过。"""
    cases = report["cases"]
    actions, documents, requests = _observed(steps)
    pathway = [f"{n} {v}" for n, v in actions.items()]
    notes = [*documents.values(), *requests.values()]
    issues, omitted = [], list(report.get("omitted", []))
    executed, displayed = [], []
    expected, warnings = {}, {}
    for case in cases:
        verdict = case["verdict"]
        if verdict in {"pending", "blocked"}:
            omitted.append(case["name"] + ("（阻塞）" if verdict == "blocked" else "（未执行）"))
        if case.get("check") == "display" or case["kind"] == "form":
            if verdict not in {"pending", "blocked"}:
                displayed.append(case)
        elif any(a.get("path") or a.get("sent") for a in case.get("actions", [])) or case.get("action_step"):
            executed.append(case)
        if verdict == "failed":
            high = case.get("check") in {"edit", "upload", "cancel", "chat"} or case.get("recovery") in {"conflict", "failed"}
            issues.append({"id": f"BUG-{len(issues) + 1:02}", "case": case["scenario"], "step": case.get("step"),
                           "title": case["name"] + " · " + _text(case.get("actual", "与预期不符"), 72)
                                if case.get("kind") == "function" else case["name"] + " · 与预期不符",
                           "severity": "高" if high else "中", "occurrences": 1,
                           "precondition": "原身份已进入目标页面，记录可读取" if case.get("actions") else "已进入目标页面"})
        case_id = f"TC{case['scenario']:02}"
        if case.get("document_status", 0) >= 400:
            warnings.setdefault(f"回读主文档 HTTP {case['document_status']}", []).append(case_id)
        for action in case.get("actions", []):
            rejections = set()
            for request in action.get("requests", []):
                status = request.get("status", 0)
                if request.get("expected_rejection"):
                    expected.setdefault(status, []).append(case_id)
                    rejections.add(f"控制台错误 · {status}")
                elif status >= 400:
                    warnings.setdefault(f"{action['phase']}请求 HTTP {status}", []).append(case_id)
            for error in action.get("observed_errors", []):
                if error not in rejections and not any(
                        error == f"控制台错误 · {r.get('status')}" for r in action.get("requests", [])):
                    warnings.setdefault("同期观察到" + error, []).append(case_id)
    notes.extend(reason + "（" + "、".join(dict.fromkeys(ids)) + "）" for reason, ids in warnings.items())
    validation = [f"HTTP {code} 按预期拒绝不合规输入（{'、'.join(ids)}）" for code, ids in expected.items()]
    summary = summary_text(report)
    if report.get("functional"):
        if not executed:
            summary = ("仅只读，未执行修改 · " if displayed else "未执行修改 · ") + summary
        elif omitted:
            summary = "部分覆盖 · " + summary
        if report.get("recovery") in {"failed", "pending", "conflict"}:
            summary += " · 有待核实的变更"
        if report.get("recovery") == "residue":
            summary += " · 有消息留存"
    if not pathway:
        pathway.append("打开入口" if steps else "尚无操作记录")
    return {"summary": summary, "path": pathway, "issues": issues, "notes": list(dict.fromkeys(notes)),
            "validation": validation,
            "uncovered": omitted, "display_count": len(displayed), "exercise_count": len(executed)}


def _functional_lines(case, run):
    """以用例为单位列出实测路径、预期、实际、响应、恢复和有序现场图。"""
    lines = []
    for name, value in [("预期", case.get("expected")), ("实际", case.get("actual")), *evidence_rows(case)]:
        if value:
            lines.append("- " + str(name) + "　" + str(value).replace("\n", " ").replace("<", "＜").replace(">", "＞"))
    for image in case.get("images", []):
        lines.append(f"- 截图　{image['caption']} · evidence/{run}/{image['file']}")
    if case.get("image_note"):
        lines.append("- " + case["image_note"])
    return lines


def _case_lines(case, actions, run_id, *, original=None):
    """分开动作与结果。业务用例展示实际证据，补判只引用原步骤，不把旧记录当作新查询。"""
    kind, verdict, seq = case["kind"], case["verdict"], case.get("step")
    label = VERDICT_LABELS.get(verdict, "未完成")
    number = case["scenario"]
    name = _text(case["name"], 44)
    field = _text(case.get("field", ""), 20)
    step = case.get("action_step")
    if kind == "field" and not step and field:
        # 历史场景名可能带有当时的私密查询条件。只保留用户可定位的字段和原用例号。
        name = f"核对「{field}」"
    if original:
        title = f"补判用例 {number} · {label}（原判步骤 {original}，补判步骤 {seq}）"
    else:
        title = f"用例 {number}　{name} · {label}" + (f"（步骤 {seq}）" if seq else "")
    lines = [f"**{title}**"]
    if verdict == "pending":
        return lines + ["- 尚无结果记录。"]
    if kind == "function":
        return lines + _functional_lines(case, run_id)
    if not step and kind != "form":
        # 旧版允许把模型描述写进 actual 和 reason，不能当作表单现场或独立执行凭证。
        if code := case.get("http_status"):
            lines.append(f"- 预期能访问页面，实际主文档 HTTP {code}。")
        elif kind == "access":
            lines.append("- 预期　进入目标页面，开始检查。")
            lines.append("- 实际　未能到达目标页面，业务用例未执行。")
        else:
            lines.append("- 已登记结果，缺少本项独立的操作证据。")
    else:
        if kind != "form":
            operation = f"步骤 {step} " + actions.get(step, _GOALS[kind])
            if conditions := case.get("conditions"):
                operation += "，条件为" + _value(conditions)
            lines.append("- " + operation)
        expected, actual = _comparison(case)
        if expected:
            basis = "" if kind == "form" else _basis(case)
            lines.append("- 预期　" + expected + (f"（{basis}）" if basis else ""))
        lines.append("- 实际　" + actual)
    if case.get("actions"):
        lines.extend(f"- {_text(key)}　{_text(value, 180)}" for key, value in evidence_rows(case))
    if kind == "form" and case.get("images"):
        for image in case["images"]:
            lines.append(f"- 截图　{image['caption']} · evidence/{run_id}/{image['file']}")
    elif screenshot := case.get("screenshot"):
        lines.append(f"- 截图　evidence/{run_id}/{_text(PureWindowsPath(screenshot).name)}")
    elif case.get("image_note"):
        lines.append("- " + _text(case["image_note"]))
    return lines


def build_report(report: dict, steps: list[dict]) -> str:
    """生成和本机卡一致的窄屏文字报告。保留初判、原始运行号和证据缺口。"""
    cases = report["cases"]
    run_id = _text(report["run_id"])
    updates = report.get("reassessments", [])
    originals = {case.get("step"): case for case in cases}
    result_steps = originals.keys() | {update["step"] for update in updates}
    observations = [step for step in steps if step["seq"] not in result_steps]
    actions, documents, requests = _observed(observations)
    target = _text(report.get("module") or report.get("operation") or "页面测试", 40)
    summary = ("原判" if updates else "") + summary_text(report)
    if report.get("functional"):
        info = report.get("overview") or overview(report, observations)
        summary = info["summary"]
        target += " · " + _text(report["environment"])
    blocks = [f"**{target}**　{summary}" + ("，另有 HTTP 异常" if documents or requests else "")]
    if documents:
        blocks.append("**页面异常**　" + "。".join(documents.values()) + "。仅凭文档状态无法判断业务接口。")
    if requests:
        blocks.append("**请求异常**　" + "。".join(requests.values()) + "。")
    if actions:
        trace = [f"{seq} {action}" for seq, action in actions.items()]
        if len(trace) > 10:
            trace = trace[:6] + [f"省略 {len(trace) - 9} 个操作"] + trace[-3:]
        blocks.append("**实测路径**　步骤 " + " → ".join(trace))
    if waited := _waits(observations):
        blocks.append("**等待记录**　" + waited + "。")
    if report.get("functional"):
        blocks.append(f"**实测范围**　{info['display_count']} 项展示，{info['exercise_count']} 项业务操作。")
        if info.get("validation"):
            blocks.append("**校验结果**　" + "。".join(info["validation"]) + "。")
        if info["issues"]:
            blocks.append("**确认问题**\n" + "\n".join(
                f"- {b['id']}　{_text(b['title'], 100)}。建议严重程度{b['severity']}，"
                f"用例 {b['case']}，步骤 {b['step']}，观察到 {b['occurrences']} 次。"
                for b in info["issues"]))
    if any(case["kind"] == "form" for case in cases):
        if not documents and not requests and actions:
            blocks.append("**异常记录**　本次步骤未记录到主文档或操作请求的 HTTP 错误。")
        blocks.append("**核对范围**　只读检查同一页面的控件、回填状态及页面约束。未验证资料值是否正确、编辑校验和保存。")
    if cases and all(case["kind"] == "field" and case["verdict"] == "undetermined"
                     and not case.get("action_step") and not case.get("http_status")
                     and not case.get("screenshot") and not case.get("image_note") for case in cases):
        # 此类旧记录仅有描述。合并说明证据缺口，同时保留每个原判编号与步骤。
        lines = ["**证据限制**　以下字段只有登记记录，缺少逐项核对时独立的操作证据，无法判断字段值是否正确。"]
        for case in cases:
            field = _text(case.get("field") or "字段", 20)
            lines.append(f"- 用例 {case['scenario']}　{field} · 未判定（步骤 {case['step']}）")
        blocks.append("\n".join(lines))
    else:
        for case in cases:
            blocks.append("\n".join(_case_lines(case, actions, run_id)))
    for update in updates:
        seq = update["reassesses"]
        case = {**{key: originals[seq][key] for key in ("name", "kind", "field") if key in originals[seq]}, **update}
        blocks.append("\n".join(_case_lines(case, actions, run_id, original=seq)))
    if report.get("functional"):
        blocks.append("**未覆盖**　" + ("、".join(_text(s) for s in info["uncovered"]) or "本次计划内没有遗漏项。"))
        blocks.append("**数据恢复**　" + (report["recovery_note"] or "未改动业务数据。"))
    blocks.append("运行号　" + run_id)
    return "\n\n".join(blocks)
