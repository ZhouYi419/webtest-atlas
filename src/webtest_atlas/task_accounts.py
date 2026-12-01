"""浏览器任务的本机身份选择与卡片回执；凭据仅以当前 Windows 用户的 DPAPI 密文落盘。"""

from uuid import uuid4

from .site_config import SiteConfigError, _seal, _unseal
from .store import _utc_now


# bind 只复核等待卡的归属；实际写入会话归属的是 bind_browser。
CARD_READ_ACTIONS = frozenset({"pending", "card", "bind", "owns_browser", "receipt", "last_browser_target"})


def available_accounts(db, deployment):
    """只列出这个部署已经验证过的身份，按卡片编号排列。"""
    return db.execute("""SELECT * FROM deployment_accounts WHERE deployment_id=?
        AND (credentials IS NOT NULL OR session IS NOT NULL) ORDER BY number""", (deployment,)).fetchall()


def selected_account(db, deployment, number, create):
    """显式编号优先；有多个且未指定时由私有卡选择。"""
    rows = available_accounts(db, deployment)
    if number is not None:
        selected = next((row for row in rows if row["number"] == number), None)
        if create or selected is None:
            raise SiteConfigError("此部署没有指定的可用账号，或指令同时要求新增账号。")
        return selected
    return rows[0] if len(rows) == 1 and not create else None


def saved_identity(row, *, identifier_only=False):
    """验证码登录仅读取所选账号的标识；密码登录另取已验证且受来源约束的口令。"""
    account = row["account_id"]
    identity = {"username": _unseal(row["username"], account + "/name")["name"]}
    if not identifier_only and row["credentials"] is not None:
        identity.update(_unseal(row["credentials"], account + "/password"))
    return identity


def card_record(db, task):
    """在私有卡上显示将要填写的实际来源、本次身份和可选择的账号。"""
    rows = db.execute("""SELECT account_id,number,username,credentials IS NOT NULL AS has_password FROM deployment_accounts
        WHERE deployment_id=? AND (credentials IS NOT NULL OR session IS NOT NULL OR account_id=?) ORDER BY number""",
                      (task["deployment_id"], task["account_id"])).fetchall()
    accounts = [{"id": row["account_id"], "number": row["number"], "has_password": bool(row["has_password"]),
                 "label": _unseal(row["username"], row["account_id"] + "/name")["name"]} for row in rows]
    fields = _unseal(task["private_fields"], task["run_id"] + "/fields")
    return {"status": "input", "purpose": "browser_task", "accounts": accounts, "url": task["login_origin"],
            "identifier_only": bool(fields.get("identifier_only")),
            "environment": task["environment"], "selected": task["account_id"], "need_password": bool(task["need_password"]),
            "new_account": bool(task["new_account"])}


def queue_identity(store, db, task, data):
    """核对私有输入，原子地交给原浏览器下一步填写；重发卡片回执不会再次提交。"""
    account, username, password = (data.get(key) for key in ("account", "username", "password"))
    run = task["run_id"]
    fields = _unseal(task["private_fields"], run + "/fields")
    identifier_only = fields.get("identifier_only")
    if identifier_only and password is not None:
        raise SiteConfigError("此次验证码登录只需提供手机号或邮箱。")
    if task["account_id"] and (account != task["account_id"] or username is not None):
        raise SiteConfigError("请沿用当前任务已选择的身份。")
    if password is not None and (not isinstance(password, str) or not 1 <= len(password) <= 2048):
        raise SiteConfigError("请填写有效的测试密码。")
    if account is None:
        if not isinstance(username, str) or not 1 <= len(username.strip()) <= 200:
            raise SiteConfigError("请填写测试账号、手机号或邮箱。")
        if not identifier_only and not password:
            raise SiteConfigError("请填写测试账号与密码。")
        username = username.strip()
        rows = db.execute("SELECT account_id,username FROM deployment_accounts WHERE deployment_id=?",
                          (task["deployment_id"],)).fetchall()
        account = next((r["account_id"] for r in rows
                        if _unseal(r["username"], r["account_id"] + "/name")["name"] == username), None)
        if account is None:
            account = str(uuid4())
            db.execute("""INSERT INTO deployment_accounts(account_id,deployment_id,username,number)
                SELECT ?,?,?,COALESCE(MAX(number),0)+1 FROM deployment_accounts WHERE deployment_id=?""",
                       (account, task["deployment_id"], _seal({"name": username}, account + "/name"), task["deployment_id"]))
    row = db.execute("SELECT * FROM deployment_accounts WHERE account_id=? AND deployment_id=?",
                     (account, task["deployment_id"])).fetchone()
    if not row:
        raise SiteConfigError("此身份不属于当前部署。")
    if identifier_only:
        identity = saved_identity(row, identifier_only=True)
    elif password is None:
        if task["need_password"] or not row["credentials"]:
            raise SiteConfigError("请补充本次登录所用的密码。")
        identity = saved_identity(row)
    else:
        identity = {"username": _unseal(row["username"], account + "/name")["name"], "password": password}
    if identifier_only or password is not None or identity.get("login") != task["login_origin"]:
        fields["try_session"] = False
    identity["login"] = task["login_origin"]
    db.execute("""UPDATE browser_tasks SET account_id=?,revision=?,identity=?,private_fields=?,phase='ready',need_password=0
                  WHERE run_id=?""", (account, row["revision"], _seal(identity, run + "/identity"),
                                      _seal(fields, run + "/fields"), run))
    reason = "已选定身份，将在原浏览器继续。"
    db.execute("UPDATE runs SET status='running',reason=? WHERE run_id=?", (reason, run))
    store._step(db, run, "waiting", reason, _utc_now())
    return {"run_id": run, "status": "running", "resume_browser": True, "reason": reason}


def private_task(store, data, run):
    """认证后的本机端点绑定会话、提供卡片并领取提交，仅受理当前会话的运行。"""
    action, session = data["action"], data["session"]
    if not isinstance(session, str) or not session:
        raise SiteConfigError("当前对话无效。")
    with store._transaction(mode="ro" if action in CARD_READ_ACTIONS else "rw") as db:
        if action == "last_browser_target":
            # 仅宿主内部调用。临时入口的密文和摘要均不作为可重开的公开网址返回。
            row = db.execute("""SELECT t.run_id, d.environment, s.site_name,
                    CASE WHEN b.entry_key IS NULL THEN d.entry_url END AS entry_url
                FROM browser_tasks t JOIN deployments d USING(deployment_id)
                LEFT JOIN site_entries s USING(deployment_id) LEFT JOIN browser_entries b ON b.entry_key=d.entry_url
                WHERE t.session_id=? ORDER BY t.rowid DESC LIMIT 1""", (session,)).fetchone()
            return {k: v for k, v in dict(row).items() if v is not None} if row else {}
        if action == "pending":
            row = db.execute("""SELECT run_id FROM browser_tasks WHERE session_id=? AND phase='input'
                              ORDER BY rowid DESC LIMIT 1""", (session,)).fetchone()
            return {"run": row[0]} if row else None
        if action == "bind_browser":
            changed = db.execute("""UPDATE browser_tasks SET session_id=? WHERE run_id=?
                                  AND (session_id IS NULL OR session_id=?)""", (session, run, session))
            return {"status": "bound" if changed.rowcount else "closed"}
        task = db.execute("""SELECT t.*,d.environment FROM browser_tasks t JOIN deployments d USING(deployment_id)
                            WHERE run_id=?""", (run,)).fetchone()
        if action == "owns_browser":
            return {"status": "bound" if task and task["session_id"] == session else "closed"}
        if not task:
            return None
        if task["session_id"] != session:
            raise SiteConfigError("此浏览器任务不属于当前对话。")
        if action == "bind":
            return {"status": "bound" if task["phase"] == "input" else "closed"}
        if action == "card":
            return card_record(db, task) if task["phase"] == "input" else {"status": "closed"}
        if action in {"submit", "receipt"} and task["phase"] not in {"input", "done"}:
            return {"run_id": run, "status": "running", "resume_browser": True, "reason": "私有输入已受理。"}
        if action == "submit" and task["phase"] == "input":
            return queue_identity(store, db, task, data)
        if action == "skip" and task["phase"] == "input":
            from .agent_browser import close_browser, BrowserTaskError
            from .browser_tasks import end_task
            handle = _unseal(task["handle"], run + "/browser")
            end_task(store, db, run, "blocked", "skipped", "已跳过登录，先前的操作可按运行编号查看。")
        elif task["phase"] == "done":
            return {"run_id": run, "status": "closed", "reason": "本次任务已经结束。"}
        else:
            raise SiteConfigError("当前任务没有等待这项输入。")
    try:
        close_browser(handle)
    except BrowserTaskError:
        pass  # 数据库已关闭该运行，退出的浏览器无法再接受操作。
    return store.get(run)
