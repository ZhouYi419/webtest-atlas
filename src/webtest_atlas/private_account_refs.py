"""本机私密点名入口把手机号或邮箱暂存为一次性引用，普通 DSH 消息只携带引用。"""

import re
import time
from uuid import uuid4

from .site_config import SiteConfigError, _seal, _unseal


def create_account_refs(db):
    """在主宿主的建库事务内准备待领取的身份引用。"""
    db.execute("""CREATE TABLE private_account_refs (
        account_ref TEXT PRIMARY KEY NOT NULL, session_id TEXT NOT NULL, identifier BLOB NOT NULL,
        expires_at INTEGER NOT NULL)""")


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
    if not isinstance(identifier, str) or not re.fullmatch(
            r"(?:[^\s@]{1,100}@[^\s@]{1,99}\.[^\s@]{1,24}|\+?[\d][\d ()-]{4,24}\d)", identifier.strip()):
        raise SiteConfigError("请在私密输入中点名一个手机号或邮箱。")
    reference = str(uuid4())
    with store._transaction() as db:
        db.execute("DELETE FROM private_account_refs WHERE expires_at<=?", (now,))
        db.execute("INSERT INTO private_account_refs VALUES(?,?,?,?)", (
            reference, session, _seal({"identifier": identifier.strip()}, reference), now + 86400))
    return {"account_ref": reference}


def consume_account_ref(db, reference):
    """建运行的同一事务中领取一次本机标识，启动前目标不明确时保留原引用。"""
    row = db.execute("DELETE FROM private_account_refs WHERE account_ref=? AND expires_at>? RETURNING identifier",
                     (reference, int(time.time()))).fetchone()
    if row is None:
        raise SiteConfigError("本次私密账号引用已使用或已过期，请在原对话重新点名。")
    return _unseal(row[0], reference)["identifier"]
