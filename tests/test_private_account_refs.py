"""核对私密点名的会话归属、一次性、保密与回滚。"""

import pytest

from webtest_atlas.private_account_refs import consume_account_ref, handle_account_ref
from webtest_atlas.site_config import SiteConfigError
from webtest_atlas.store import Store


def test_private_reference_ownership_and_transaction(tmp_path):
    """一个对话签发的引用仅本会话可用；运行创建失败回滚后仍可继续原目标。"""
    path = tmp_path / "atlas.sqlite3"
    store = Store(path)
    phone = "18800001020"
    reserved = handle_account_ref(store, {"session": "local-A", "action": "reserve_account_ref", "identifier": phone})
    key = reserved["account_ref"]
    query = {"action": "owns_account_ref", "account_ref": key}
    assert handle_account_ref(store, {**query, "session": "local-A"})["status"] == "bound"
    assert handle_account_ref(store, {**query, "session": "local-B"})["status"] == "closed"
    assert phone.encode() not in path.read_bytes()
    with pytest.raises(RuntimeError):
        with store._transaction() as db:
            assert consume_account_ref(db, key) == {"identifier": phone}
            raise RuntimeError("模拟任务创建失败")
    with store._transaction() as db:
        assert consume_account_ref(db, key) == {"identifier": phone}
    with store._transaction() as db, pytest.raises(SiteConfigError, match="已使用或已过期"):
        consume_account_ref(db, key)


def test_mixed_credentials_bind_target_and_retry(tmp_path):
    """一次混输只为相同会话、目标和输入建立一个引用，重试不覆盖其他请求。"""
    store = Store(tmp_path / "atlas.sqlite3")
    request = {"action": "reserve_account_ref", "session": "example",
               "request_id": "834a51e2-b593-4c18-91b9-ef982f9ce7f9",
               "identifier": "synthetic-member", "password": "synthetic-private-example",
               "entry_url": "http://127.0.0.1:3002/case", "environment": "测试环境"}
    ref = handle_account_ref(store, request)["account_ref"]
    assert handle_account_ref(store, request)["account_ref"] == ref
    for replacement in [{"session": "different"}, {"password": "other"}, {"entry_url": "https://else.example/"}]:
        with pytest.raises(SiteConfigError, match="已更改"):
            handle_account_ref(store, {**request, **replacement})
    for value in [request["identifier"], request["password"]]:
        assert value.encode() not in store.db_path.read_bytes()
    with store._transaction() as db:
        assert consume_account_ref(db, ref) == {k: request[k] for k in ("identifier", "password", "entry_url", "environment")}
    with pytest.raises(SiteConfigError, match="指定.*站点"):
        handle_account_ref(store, {k: v for k, v in request.items() if k != "entry_url"})


def test_named_target_requires_one_registered_site(tmp_path):
    """模型看不到密码，也不能凭自己猜的站名领取另一个站点的凭据。"""
    from webtest_atlas.browser_tasks import claim_identity

    store = Store(tmp_path / "atlas.sqlite3")
    with store._transaction() as db:
        target = store._bind_site(db, "青河", "测试环境", "https://first.example.test/")
        other = store._bind_site(db, "江城", "测试环境", "https://second.example.test/")
        production = store._bind_site(db, "青河", "生产环境", "https://prod.example.test/")
    data = {"action": "reserve_account_ref", "session": "local-A", "identifier": "qa-user",
            "password": "qa-sample", "environment": "测试环境"}
    for words in ("只有账号没有目标", "青河和江城都要去"):
        with pytest.raises(SiteConfigError, match="确定.*站点"):
            handle_account_ref(store, {**data, "scope_text": words})
    words = "帮忙捎上本次回执，测试环境，用这组信息进青河。"
    ref = handle_account_ref(store, {**data, "scope_text": words})["account_ref"]
    for wrong in (other, production):
        with pytest.raises(SiteConfigError, match="目标不符"), store._transaction() as db:
            claim_identity(db, ref, wrong, wrong["entry_url"], "password")
    with store._transaction() as db:
        assert claim_identity(db, ref, target, target["entry_url"], "password") == (
            "qa-user", {"username": "qa-user", "password": "qa-sample"})
    assert words.encode() not in store.db_path.read_bytes()
