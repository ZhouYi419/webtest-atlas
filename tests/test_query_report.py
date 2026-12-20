"""用合成步骤核对结案及历史报告，不打开浏览器或真实运行库。"""

from collections import Counter
from copy import deepcopy

from webtest_atlas.query_report import build_report, summary_text


def _report(*cases, module="个人中心", additions=()):
    """给原判分配计划序号，补判仅追加到历史，不掺入原统计。"""
    counts = Counter(case["verdict"] for case in cases)
    return {"run_id": "test-run", "module": module, "operation": "查看资料",
            "cases": [{"scenario": n, "conditions": {}, **case} for n, case in enumerate(cases, 1)],
            "pending": counts.pop("pending", 0), "counts": counts, "reassessments": list(additions)}


def _steps(*details):
    """保持步骤原顺序和编号，时间戳不作为响应时间的依据。"""
    return [{"seq": n, "status": "read", "detail": detail, "recorded_at": "2026-01-01"}
            for n, detail in enumerate(details, 1)]


def test_profile_report_distinguishes_document_error_and_form_checks():
    """一次进入页面后核对三项。HTTP 500 和等待独立报告，不改写控件结论、不复述身份。"""
    steps = _steps("已打开入口。", "已选定登录方式和身份，将在原浏览器继续。",
                   "已核对受保护页面：张小明 13900000000", "hover · img · avatar",
                   "本次操作仍在处理。请用 observe 等待原结果。", "本次操作仍在处理。",
                   "等待结束，已观察到可交互页面。前后观察跨度约 48 秒，含调用间隔，不代表页面响应耗时。",
                   "click · menuitem · user 个人中心", "主文档 HTTP 500，页面仍可交互。不能据此判断业务接口状态。",
                   "主文档 HTTP 500，页面仍可交互。", "核对昵称回填 · 通过", "核对性别单选 · 通过",
                   "核对生日日期 · 断言失败")
    common = {"kind": "form", "basis": "当前页面可见控件、回填状态与控件自身约束"}
    report = _report(
        {**common, "name": "核对昵称回填", "field": "昵称", "control": "text", "step": 11,
         "expected": "「昵称」输入框可见", "actual": "输入框可见，已回填", "verdict": "passed"},
        {**common, "name": "核对性别单选", "field": "性别", "control": "radio", "step": 12,
         "expected": "「性别」单选组可见，单选互斥", "actual": "单选组可见，2 个选项，已选 1 项", "verdict": "passed"},
        {**common, "name": "核对生日日期", "field": "生日", "control": "date", "step": 13,
         "expected": "「生日」日期框可见，回填日期有效", "actual": "日期框可见，已回填，日期不存在",
         "verdict": "failed", "image_note": "表单可能含个人资料，仅保留脱敏控件状态。"})
    text = build_report(report, steps)
    assert "通过 2 项，断言失败 1 项" in text.splitlines()[0] and "异常" in text.splitlines()[0]
    assert text.count("主文档 HTTP 500") == 1 and "步骤 9 主文档 HTTP 500，页面仍可交互" in text
    assert "4 悬停头像 → 8 点击「个人中心」" in text and "步骤 5–7 等待结束" in text
    for word in ("13900000000", "张小明", " 0 项", "observe", "48 秒", "avatar", "menuitem", "user"):
        assert word not in text
    assert "只读" in text and "未验证资料值" in text and "仅保留脱敏控件状态" in text
    for case in report["cases"]:
        assert f"用例 {case['scenario']}" in text and f"步骤 {case['step']}" in text
        assert case["expected"] in text and case["actual"] in text and case["name"] in text
    assert text.count(common["basis"]) <= 1 and text.endswith("test-run")


def test_legacy_field_notes_do_not_become_new_observations():
    """过去登记的字段缺少独立执行依据。保留原判、字段和编号，隐藏当时的原值与自由说明。"""
    cases = [{"name": f"资料项{field}当前值{value}", "field": field, "kind": "field", "step": n,
              "verdict": "undetermined", "conditions": {field: value}, "actual": value, "reason": value}
             for n, (field, value) in enumerate((("昵称", "橙色小熊"), ("性别", "女"), ("生日", "2001-09-30")), 3)]
    text = build_report(_report(*cases), _steps("hover · img · 头像", "click · menuitem · 个人中心"))
    assert "未判定 3 项" in text and "通过" not in text and text.count("独立的操作证据") == 1
    assert "1 悬停头像 → 2 点击「个人中心」" in text
    for case in cases:
        assert case["field"] in text and f"步骤 {case['step']}" in text and case["actual"] not in text


def test_query_failure_locates_row_and_hides_private_details():
    """结果行很多列时也要保留导致错误的字段，截图只给运行库相对位置。"""
    report = _report(
        {"name": "按归属组筛选", "kind": "filter", "field": "归属组", "conditions": {"归属组": "西区"},
         "verdict": "failed", "step": 4, "action_step": 3, "expected": {"归属组": "西区"},
         "actual": {"编号": "Q-321", "昵称": "橙色小熊", "生日": "2001-09-30", "账号": "demo-root", "归属组": "东区"},
         "row_number": 2, "basis": "本次实际提交的条件和对应结果行",
         "screenshot": r"C:\Users\TESTER\data\evidence\test-run\4-1a32baf303de.png"}, module="工单")
    text = build_report(report, _steps("已打开入口。", "select · combobox · 归属组", "click · button · 查询"))
    assert "断言失败 1 项" in text and "步骤 3 点击「查询」" in text and "步骤 4" in text
    assert "归属组=西区" in text and "第 2 行" in text and "归属组=东区" in text and "Q-321" in text
    assert "本次实际提交的条件和对应结果行" in text and "evidence/test-run/4-1a32baf303de.png" in text
    for private in ("橙色小熊", "2001-09-30", "demo-root", "TESTER"):
        assert private not in text


def test_reassessment_refs_original_step_and_keeps_original_counts():
    """补判使用原操作，区分临时规则和长期版本，不假报再次查询或重新截图。"""
    common = {"action_step": 2, "conditions": {"编号": "Q-321"}, "actual": {"编号": "Q-321", "状态": "处理中"}}
    original = {**common, "name": "检查处理状态", "kind": "field", "field": "状态", "step": 6,
                "verdict": "undetermined", "expected": "缺少该字段的业务预期",
                "screenshot": r"C:\evidence\test-run\6-432873c24321.png"}
    updated = {**common, "scenario": 1, "reassesses": 6, "expected": "已关闭", "actual": "处理中",
               "rules": [{"scope": "temporary"}], "verdict": "failed", "step": 9}
    revision = {**updated, "expected": "处理中", "verdict": "passed", "rules": [{"revision": 7}], "step": 11}
    report = _report(original, module="工单", additions=(updated, revision))
    steps = _steps("已打开入口。", "click · button · 查询")
    saved = deepcopy((report, steps))
    text = build_report(report, steps)
    assert text.splitlines()[0] == "**工单**　原判未判定 1 项" and "缺少该字段的业务预期" in text
    assert "补判用例 1 · 断言失败（原判步骤 6，补判步骤 9）" in text and "仅本次有效" in text
    assert "补判用例 1 · 通过（原判步骤 6，补判步骤 11）" in text and "第 7 版" in text
    assert text.count("6-432873c24321.png") == 1 and (report, steps) == saved


def test_blocked_entry_keeps_path_without_claiming_a_business_check():
    """入口打不开时说明最后的动作和阻塞影响，不能把用户资料或模型猜测当作实际结果。"""
    report = _report({"kind": "access", "name": "进入个人中心", "verdict": "blocked",
                      "actual": "用户名为测试账号，可能权限不足", "step": 4})
    text = build_report(report, _steps("已打开入口。", "hover · img · 头像", "click · button · 头像"))
    assert "悬停头像 → 3 点击头像" in text and "未能到达目标页面" in text
    assert "业务用例未执行" in text and "用户名" not in text and "权限不足" not in text


def test_business_request_errors_distinct_from_login_and_main_document():
    """只列已确认的异常动作请求。入口状态、认证提交和查询请求不能相互代替。"""
    report = _report(
        {"kind": "access", "name": "访问工单", "verdict": "blocked", "step": 4, "http_status": 403,
         "actual": "身份：张小明，无权查看", "image_note": "无法安全截取对应的页面区域，已保留文字证据。"},
        {"kind": "filter", "name": "再次查询", "verdict": "pending"}, module="工单")
    steps = _steps("submit_login · button · 登录 · 提交期间观察到同一页面的 POST 返回 HTTP 401，仍需核对页面结果。",
                   "click · button · 查询 · 请求 GET /api/private · HTTP 502", "click · button · 详情 · 请求对应关系待核实")
    text = build_report(report, steps)
    assert "阻塞 1 项，未完成 1 项" in text and "尚无结果" in text and "主文档 HTTP 403" in text
    assert "步骤 2 点击「查询」，请求返回 HTTP 502" in text and "无法安全截取" in text
    assert all(word not in text for word in ("张小明", "401", "/api", "独立的操作证据", "主文档 HTTP 502"))


def test_long_run_preserves_relevant_actions_and_omits_unknown_details():
    """链路过长时保留首尾和每项实际动作，未结束的等待不得显示为页面就绪。"""
    report = _report({"name": "翻页\n|**检查**", "kind": "pagination", "action_step": 8, "step": 17,
                      "previous_page": "1", "page": "2", "expected": {"状态": "待审核"},
                      "actual": {"状态": "待审核"}, "verdict": "passed"}, module="工单")
    steps = _steps(*["scroll"] * 7, "click · button · 下一页", *["scroll"] * 6,
                   "本次操作仍在处理。", "本次操作等待计时已达 300 秒。")
    text = build_report(report, steps)
    assert "省略 5 个操作" in text and "步骤 8 点击「下一页」" in text and "1 → 2" in text
    assert "步骤 15–16 曾观察到处理中" in text and "300 秒" not in text and "\n|" not in text and "**检查**" not in text
    assert summary_text(_report()) == "尚无已执行场景"


def test_legacy_login_and_menu_waits_are_separate():
    """旧版登录协议长文本应缩为操作，等待分段按实际步骤显示，不能用时间间隔推算网站慢。"""
    pending = "本次操作仍在处理。请用 observe 等待原结果，不能重复提交或引用旧内容。"
    ready = "等待约 18 秒后已读到页面内容。"
    steps = _steps(
        "已打开入口。", "click · tab · 密码登录", "click · checkbox · 登录您的帐户即表示您同意 《用户协议》",
        pending, ready, "submit_login · button · 登录", pending, ready, "已核对受保护页面：模拟姓名",
        pending, pending, pending, "hover · img · avatar", pending, pending, pending, "click · menuitem · user 个人中心")
    text = build_report(_report(), steps)
    assert "2 点击「密码登录」标签 → 3 点击登录协议选框" in text
    assert "步骤 4–5、7–8 等待结束，步骤 10–12、14–16 曾观察到处理中" in text
    assert "13 悬停头像 → 17 点击「个人中心」" in text
    for word in ("点击控件", "选中", "模拟姓名", "18 秒", "您的帐户", "observe", "未记录结束信号"):
        assert word not in text
