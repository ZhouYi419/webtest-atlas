"""从 DSH 已认证的本机卡片接收一次操作；账号密码只经过子进程标准输入。"""

import json
import os
import sqlite3
import sys
from pathlib import Path
from uuid import UUID

from stdio import restore_driver_options

from webtest_atlas.store import RunStoreVersionError, Store
from webtest_atlas.site_config import SiteConfigError
from webtest_atlas.private_account_refs import handle_account_ref
from webtest_atlas.task_accounts import CARD_READ_ACTIONS, private_task


def handle_input(data: dict, path: Path) -> dict:
    """只有输入框能初始化新库。宿主的会话销毁通知不接受外部运行号，也不能创建新库。"""
    action = data["action"]
    run = str(UUID(data["run"])) if "run" in data else None
    no_card = {"pending": {"run": None}, "receivers": {"receivers": []}}.get(action, {"status": "closed"})
    try:
        store = Store(path, initialize=action == "composer_ready" and not path.exists())
    except FileNotFoundError:
        if action == "dispose_session":
            return {"status": "closed", "count": 0}
        if action in CARD_READ_ACTIONS:
            return no_card
        raise SiteConfigError("本机运行库尚未就绪，请先从当前版本的 DSH 宿主发起任务。") from None
    try:
        if action == "composer_ready":
            # 只有当前版本运行库可以打开，才允许本机输入栏接收本轮消息。
            with store._transaction(mode="ro") as db:
                db.execute("SELECT 1 FROM private_account_refs LIMIT 0")
            return {"ready": True}
        if action in {"reserve_account_ref", "owns_account_ref"}:
            return handle_account_ref(store, data)
        if action == "dispose_session":
            if run is not None:
                raise SiteConfigError("关闭会话时不能指定其他运行。")
            from webtest_atlas.browser_tasks import dispose_session
            return dispose_session(store, data.get("session"), data.get("disposed_at"))
        if action in {"bind_report", "report_index", "report", "report_image"}:
            from webtest_atlas.report_evidence import private_evidence
            return private_evidence(store, data, run)
        result = private_task(store, data, run)
        # 验证码填写可能自己触发登录。等原窗口写回回执后才处理期间到达的停止请求。
        if action == "submit" and "code" in data and run and result and result.get("resume_browser"):
            from webtest_atlas.browser_tasks import pending_stop
            if pending_stop(store, run):
                return {"status": "closed", "run_id": run}
    except RunStoreVersionError as exc:
        if action in CARD_READ_ACTIONS and exc.version in (0, 2, 3):
            return no_card
        raise
    return no_card if result is None else result


def main() -> None:
    """本机卡片可看账号，提交结果及错误只向所属浏览器返回固定诊断和脱敏证据。"""
    try:
        data = json.loads(sys.stdin.buffer.read(16385))
        result = handle_input(data, Path(os.environ.get("WEBTEST_ATLAS_DB", ".local/atlas.sqlite3")))
    except RunStoreVersionError as exc:
        result = {"status": "error", "reason": str(exc)}
    except SiteConfigError as exc:
        result = {"status": "invalid", "reason": str(exc)}
    except (ValueError, TypeError, KeyError, sqlite3.Error, OSError):
        result = {"status": "error", "reason": "本机未能处理本次输入。请核对当前任务后重试。"}
    print(json.dumps(result, ensure_ascii=True))


if __name__ == "__main__":
    restore_driver_options()
    main()
