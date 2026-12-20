"""从独立服务端核对判定，覆盖假成功、响应丢失、竞争与保护性拒绝。"""

import json

import pytest

from examples.functional_site import ORIGINAL
from test_functional_actions import page_case
from webtest_atlas.functional_browser import execute, snapshot
from webtest_atlas.functional_plan import design_cases


@pytest.mark.browser
@pytest.mark.parametrize(("path", "label", "kind", "fault", "verdict", "recovery", "calls"), [
    ("product", "单价", "edit", "fake", "failed", "unchanged", 1),
    ("product", "单价", "edit", "late-form", "passed", "restored", 2),
    ("product", "单价", "edit", "sibling", "failed", "conflict", 1),
    ("product", "单价", "edit", "conflict", "undetermined", "conflict", 1),
    ("product", "单价", "edit", "lost", "error", "restored", 2),
    ("product", "单价", "edit", "restore", "passed", "failed", 2),
    ("product", "单价", "cancel", "cancel", "failed", "restored", 2),
    ("product", "单价", "above", "", "passed", "unchanged", 0),
    ("product", "单价", "edit", "wrong-id", "blocked", "unchanged", 0),
    ("product", "单价", "edit", "omit-version", "blocked", "unchanged", 0),
    ("product", "单价", "edit", "wrong-path", "blocked", "unchanged", 0),
    ("product", "单价", "edit", "cross", "blocked", "unchanged", 0),
    ("product", "单价", "edit", "change-account", "blocked", "untouched", 0),
    ("settings", "通知开关", "edit", "swap-before-request", "blocked", "untouched", 0),
    ("product", "单价", "edit", "redirect", "error", "pending", 1),
    ("profile", "昵称", "required", "", "passed", "unchanged", 0),
    ("profile", "昵称", "too_long", "", "passed", "unchanged", 0),
    ("profile", "头像", "file_size", "upload", "failed", "restored", 2),
    ("profile", "头像", "upload", "crop", "passed", "restored", 2),
    ("library", "资料", "upload", "", "passed", "restored", 2),
    ("library", "资料", "file_type", "upload", "failed", "restored", 2),
    ("library", "资料", "file_size", "", "passed", "unchanged", 1),
    ("badge", "修改标识", "upload", "", "passed", "restored", 2),
    ("linked", "商品名称", "edit", "", "passed", "restored", 2),
    ("linked", "商品名称", "edit", "stale", "failed", "restored", 2),
    ("native", "书名", "edit", "", "passed", "restored", 2),
    ("profile", "头像", "file_type", "", "passed", "unchanged", 1),
    ("profile", "头像", "file_type", "throttle", "error", "unchanged", 1),
    ("settings", "通知开关", "edit", "error", "error", "unchanged", 1),
    ("settings", "区域", "edit", "", "passed", "restored", 2),
    ("reading", "书架名称", "edit", "document", "passed", "restored", 2),
])
def test_real_result(monkeypatch, path, label, kind, fault, verdict, recovery, calls):
    """先看真实接收次数和最终数据，再查文字、图片与泄漏防护。"""
    with page_case(monkeypatch, path, fault) as (worker, site, spec):
        original = snapshot(worker, spec)
        plan = design_cases(original, spec)
        case = next(item for item in plan["scenarios"] if item["field"] == label and item["check"] == kind)
        result = execute(worker, spec, original, case, "0f87a922")
        photos = result.pop("photos")
        assert len(site.calls) == calls, result
        assert (result["verdict"], result["recovery"]) == (verdict, recovery), result
        if fault in ("change-account", "swap-before-request"):
            assert "登录身份" in result["actual"] and site.state == ORIGINAL
        if recovery in ("unchanged", "restored"):
            assert site.state == ORIGINAL
        if verdict != "passed" or fault in {"restore", "document"}:
            assert photos and all(p["data"].startswith("iVBORw0KGgo") for p in photos), result
        serialized = json.dumps(result, ensure_ascii=False)
        assert not any(s in serialized for s in ("合成小松鼠", "2024-02-29", "must-not-copy", "not-conversation"))


@pytest.mark.browser
def test_block_legacy_attachment_above_new_limit(monkeypatch):
    """历史原件已不符合当前大小限制时不能试传新文件，保留阻塞证据并核对服务端零写入。"""
    with page_case(monkeypatch, "badge") as (worker, site, spec):
        worker._active().locator("input[type=file]").evaluate("el=>el.dataset.maxSize='8'")
        group = snapshot(worker, spec)
        assert group["controls"]["修改标识"]["value"] and "attachment" not in group
        case = next(c for c in design_cases(group, spec)["scenarios"] if c["check"] == "upload")
        result = execute(worker, spec, group, case, "0f87a922")
        assert result["verdict"] == "blocked" and "可原样恢复" in result["actual"]
        assert not site.calls and site.state == ORIGINAL


@pytest.mark.browser
def test_delayed_linkage_shares_one_change(monkeypatch):
    """延迟自动保存只应产生一次测试和一次恢复，联动要来自真正变为禁用的相邻控件。"""
    with page_case(monkeypatch, "settings", "delayed", fields=["通知开关"]) as (worker, site, spec):
        before = snapshot(worker, spec)
        display, edit = design_cases(before, spec)["scenarios"]
        assert edit["linkage"] and display["check"] == "display"
        result = execute(worker, spec, before, edit, "c4113200")
        assert result["verdict"] == "passed" and "区域" in result["actual"], result
        assert result["recovery"] == "restored" and len(site.calls) == 2 and site.state == ORIGINAL


@pytest.mark.browser
def test_deep_repeat_real_transitions(monkeypatch):
    """深度模式须真实切换三次，再提交和恢复各一次，验证连续切换后的最终状态。"""
    with page_case(monkeypatch, "profile", depth="deep") as (worker, site, spec):
        before = snapshot(worker, spec)
        case = next(c for c in design_cases(before, spec)["scenarios"] if c["check"] == "repeat")
        worker._active().evaluate("""() => document.addEventListener('change', e => {
            if(e.target.type==='radio')sessionStorage.setItem('moves',(sessionStorage.moves||'')+e.target.value)
        })""")
        result = execute(worker, spec, before, case, "c4113200")
        assert result["verdict"] == "passed" and result["recovery"] == "restored", result
        assert worker._active().evaluate("sessionStorage.moves") == "ABA"
        assert len(site.calls) == 2 and site.state == ORIGINAL


@pytest.mark.browser
@pytest.mark.parametrize("fault,verdict", [("", "passed"), ("partial", "failed")])
def test_combined_fields_commit_once_and_restore_only_actual_changes(monkeypatch, fault, verdict):
    """两字段一次保存时识别只持久化一项的缺陷。恢复只操作发生过变更的字段。"""
    with page_case(monkeypatch, "product", fault, depth="deep") as (worker, site, spec):
        before = snapshot(worker, spec)
        case = next(c for c in design_cases(before, spec)["scenarios"] if c["check"] == "combination")
        result = execute(worker, spec, before, case, "c4113200")
        assert result["verdict"] == verdict and result["recovery"] == "restored", result
        first = site.calls[0][2]
        assert first["price"] != ORIGINAL["price"] and first["title"] != ORIGINAL["title"]
        if fault:
            assert "只保存了「品名」" in result["actual"] and result["photos"]
            assert not any("单价" in step for step in result["actions"][1]["path"])
        assert site.state == ORIGINAL and len(site.calls) == 2
