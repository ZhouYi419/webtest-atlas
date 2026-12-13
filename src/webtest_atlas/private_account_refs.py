"""将本机输入的账号及指定部署的密码封装成一次性引用，普通 DSH 消息只携带引用。"""

import re
import time
from uuid import UUID, uuid4

from .site_config import SiteConfigError, _seal, _unseal


def create_account_refs(db):
    """在主宿主的建库事务内准备待领取的身份引用。"""
    db.execute("""CREATE TABLE private_account_refs (
        account_ref TEXT PRIMARY KEY NOT NULL, session_id TEXT NOT NULL, identifier BLOB NOT NULL,
        expires_at INTEGER NOT NULL)""")


def registered_target(db, text):
    """没有网址时，只向原话中唯一点名的已登记站点签发带密码的引用。"""
    if not isinstance(text, str) or not text:
        raise SiteConfigError("请指定这组账号密码要登录的站点。")
    words = text.casefold()
    names = [name for (name,) in db.execute("SELECT DISTINCT site_name FROM site_entries")
             if name.casefold() in words]
    if len(names) != 1:
        raise SiteConfigError("无法确定这组密码对应的站点。请加上一个网址，或只发要求，在本机卡填写。")
    return names[0]


def handle_account_ref(store, data):
    """同源私有输入可签发引用；守卫只查本对话归属，不向聊天返回账号。"""
    session = data.get("session")
    if not isinstance(session, str) or not re.fullmatch(r"[\w-]{1,128}", session):
        raise SiteConfigError("当前对话无效。")
    now = int(time.time())
    if data["action"] == "owns_account_ref":
        with store._transaction(mode="ro") as db:
            row = db.execute("""SELECT 1 FROM private_account_refs
                WHERE account_ref=? AND session_id=? AND expires_at>?""", (data.get("account_ref"), session, now)).fetchone()
            return {"status": "bound" if row else "closed"}
    identifier = data.get("identifier")
    if not isinstance(identifier, str) or not identifier.strip() or len(identifier) > 256 or re.search(r"[\x00-\x1f\x7f]", identifier):
        raise SiteConfigError("请填写一个有效账号。")
    payload = {"identifier": identifier.strip()}
    for field, maximum in (("entry_url", 2048), ("site_name", 63), ("environment", 40), ("password", 2048)):
        if field not in data:
            continue
        value = data[field]
        if not isinstance(value, str) or not 1 <= len(value) <= maximum or re.search(r"[\x00-\x1f\x7f]", value):
            raise SiteConfigError("请核对指定的部署和凭据。")
        payload[field] = value
    try:
        reference = str(UUID(data["request_id"])) if "request_id" in data else str(uuid4())
    except (ValueError, TypeError, AttributeError):
        raise SiteConfigError("本次输入的提交编号无效。") from None
    with store._transaction() as db:
        if "password" in payload and not (payload.get("entry_url") or payload.get("site_name")):
            payload["site_name"] = registered_target(db, data.get("scope_text"))
        db.execute("DELETE FROM private_account_refs WHERE expires_at<=?", (now,))
        prior = db.execute("SELECT session_id, identifier FROM private_account_refs WHERE account_ref=?", (reference,)).fetchone()
        if prior is not None:
            if prior[0] != session or _unseal(prior[1], reference) != payload:
                raise SiteConfigError("本次输入已更改，请重新提交。")
            return {"account_ref": reference}
        db.execute("INSERT INTO private_account_refs VALUES(?,?,?,?)", (
            reference, session, _seal(payload, reference), now + 86400))
    return {"account_ref": reference}


def consume_account_ref(db, reference):
    """建运行的同一事务中领取一次本机标识，启动前目标不明确时保留原引用。"""
    row = db.execute("DELETE FROM private_account_refs WHERE account_ref=? AND expires_at>? RETURNING identifier",
                     (reference, int(time.time()))).fetchone()
    if row is None:
        raise SiteConfigError("本次私密账号引用已使用或已过期，请在原对话重新点名。")
    return _unseal(row[0], reference)
