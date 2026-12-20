"""核对每次授权动作的真实服务端请求、现场图与独立重读。"""

import json
from contextlib import ExitStack, contextmanager

import pytest

from examples.functional_site import functional_site
from webtest_atlas.agent_browser import _Session
from webtest_atlas.functional_actions import act, file_or_value
from webtest_atlas.functional_files import file_sample, original_file
from webtest_atlas.functional_plan import FunctionalSpec, sample
from webtest_atlas.functional_state import changes, revisit, snapshot


@contextmanager
def page_case(monkeypatch, path, fault="", **params):
    """启动当前用例专用浏览器及合成测试站。"""
    monkeypatch.setenv("WEBTEST_ATLAS_HEADED", "0")
    with functional_site(fault) as site, ExitStack() as stack:
        worker = _Session(stack)
        worker.start(f"http://127.0.0.1:{site.server_port}/{path}", testing=True)
        spec = FunctionalSpec(module="测试", **params).model_dump()
        yield worker, site, spec


@pytest.mark.browser
@pytest.mark.parametrize(("path", "label"), [
    ("product", "单价"), ("settings", "通知开关"), ("profile", "类别"), ("profile", "头像"), ("reading", "书架名称")])
def test_scoped_action_and_restore(monkeypatch, path, label):
    """输入、切换、上传及恢复各触发一次真实写入，验证重读的值和安全请求标识。"""
    with page_case(monkeypatch, path) as (worker, site, spec):
        before = snapshot(worker, spec)
        item = before["controls"][label]
        file = item["type"] == "file"
        desired = (file_sample(worker._active(), item, "upload", "a012bcde") if file
                   else sample(item, "edit", "a012bcde"))
        result = act(worker, spec, before, label, "upload" if file else "edit", desired)
        image = result.pop("image")
        assert result["sent"] and not result["pending"] and not result.get("blocked"), result
        assert image and image["data"].startswith("iVBORw0KGgo")
        assert len(site.calls) == 1
        proof = result["requests"][0]
        assert proof["status"] == 200 and proof["identifiers"]["data.recordId"] == "OBJ-25", proof
        assert "must-not-copy" not in str(result) and "not-conversation" not in str(result)
        current = revisit(worker, spec, before)
        assert changes(before, current) == [label]
        assert current["controls"][label]["value"] == file_or_value(desired)
        original = original_file(before) if file else item["value"]
        recovery = act(worker, spec, current, label, "edit", original, restore=True)
        recovery.pop("image")
        assert recovery["sent"] and len(site.calls) == 2, recovery
        assert not changes(before, revisit(worker, spec, current))
        assert "合成小松鼠" not in json.dumps(result, ensure_ascii=False)
