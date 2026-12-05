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
            assert consume_account_ref(db, key) == phone
            raise RuntimeError("模拟任务创建失败")
    with store._transaction() as db:
        assert consume_account_ref(db, key) == phone
    with store._transaction() as db, pytest.raises(SiteConfigError, match="已使用或已过期"):
        consume_account_ref(db, key)
