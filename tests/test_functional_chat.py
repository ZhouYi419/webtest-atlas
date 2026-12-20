"""对话证据必须来自本轮实际回答及关联响应，不能泄漏登录标识。"""

import json

import pytest

from test_functional_actions import page_case
from webtest_atlas.action_evidence import business_fields
from webtest_atlas.functional_browser import execute, snapshot
from webtest_atlas.functional_plan import design_cases
from webtest_atlas.query_report import evidence_rows


def test_privacy_and_aliases():
    """识别不同对象编号，同时跳过授权、用户联系方式、验证码和多条记录。"""
    data = {"auth": {"sessionId": "login"}, "conversation_id": "BUS-2", "订单编号": "ZG-42",
            "sessionId": "browser-secret", "user": {"mobileNo": "1200112"}, "trace_id": "TRACE-A",
            "rows": [{"orderId": 11}, {"orderId": 12}], "smsCode": "53120", "code": "491010",
            "valid": True, "paid": False, "audio": "hidden", "invalid": "not-an-id"}
    assert business_fields(data, str, conversation=True, secrets={"browser-secret"}) == {
        "conversation_id": "BUS-2", "订单编号": "ZG-42", "trace_id": "TRACE-A"}
    assert "sessionId" not in business_fields(data, str)


@pytest.mark.browser
@pytest.mark.parametrize(("fault", "verdict"), [
    ("", "passed"), ("forget", "failed"), ("switch", "failed"), ("alias", "passed"), ("missing", "undetermined")])
def test_conversation_evidence(monkeypatch, fault, verdict):
    """首轮问题含编号，第二轮问题不含答案。只按新增回答判定，报告每轮实际业务标识。"""
    with page_case(monkeypatch, "chat", fault, conversation=True) as (worker, site, spec):
        group = snapshot(worker, spec)
        case = design_cases(group, spec)["scenarios"][0]
        result = execute(worker, spec, group, case, "a012bcde")
        images = result.pop("photos")
        assert len(site.calls) == 2 and result["verdict"] == verdict, result
        assert result["recovery"] == "residue" and "AT-" not in site.history[1]
        assert len(result["actions"]) == 2
        replies = [value for key, value in evidence_rows(result) if key == "回复"]
        assert replies == ["「已记住」", "「找不到」" if fault == "forget" else "「AT-a012bcde」"]
        first, second = [a["requests"][0] for a in result["actions"]]
        assert first["stream"] == "已收到结束标记" and first["duration_ms"] >= 0
        assert 0 <= first["first_chunk_ms"] <= first["duration_ms"]
        assert first["identifiers"]["messageId"] == "MSG-1"
        assert second["identifiers"]["messageId"] == "MSG-2"
        if fault == "missing":
            assert "identifier_note" in result
        else:
            assert first["identifiers"]["thread_id" if fault == "alias" else "sessionId"] == site.thread
        if fault in {"forget", "switch"}:
            assert any(i["caption"] == "第 2 轮助手回复" for i in images)
        assert all(x not in json.dumps(result) for x in ("not-public", "never-copy-this"))


@pytest.mark.browser
@pytest.mark.parametrize("fault", ["sent-thread", "thread-header", "private-thread"])
def test_conversation_identifier_sources(monkeypatch, fault):
    """区分仅由前端发出的会话号和服务端确认的对话号，过滤与 Cookie 同值的字段和通用会话头。"""
    with page_case(monkeypatch, "chat", fault, conversation=True) as (worker, site, spec):
        group = snapshot(worker, spec)
        case = design_cases(group, spec)["scenarios"][0]
        result = execute(worker, spec, group, case, "02345678")
        rows = evidence_rows(result)
        assert len(site.calls) == 2 and "private-session-value" not in json.dumps(result)
        if fault == "thread-header":
            assert ("x-conversation-id", site.thread) in rows and result["verdict"] == "passed"
        else:
            assert result["verdict"] == "undetermined" and "identifier_note" in result
            if fault == "sent-thread":
                assert rows.count(("发送参数", "sessionId=chat-request-91")) == 2
            else:
                assert not any(key == "发送参数" for key, _ in rows)
