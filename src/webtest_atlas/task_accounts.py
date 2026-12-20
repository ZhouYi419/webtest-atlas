"""浏览器任务的本机身份选择与卡片回执；凭据仅以当前 Windows 用户的 DPAPI 密文落盘。"""

import os
from uuid import uuid4

from . import auth_receivers, functional_access
from .site_config import SiteConfigError, _seal, _unseal
from .store import _owner_exited, _process_stamp, _utc_now


# bind 只复核等待卡的归属；实际写入会话归属的是 bind_browser。
CARD_READ_ACTIONS = frozenset({"receivers", "pending", "card", "bind", "owns_browser", "receipt", "last_browser_target"})


LOGIN_METHODS = ("password", "verification_code")


def available_accounts(db, deployment):
    """列出当前部署已经验证过的身份，稳定编号与推荐顺序分别计算。"""
    return db.execute("""SELECT * FROM deployment_accounts WHERE deployment_id=?
        AND (credentials IS NOT NULL OR session IS NOT NULL) ORDER BY number""", (deployment,)).fetchall()


def account_matches(db, deployment, label):
    """仅在本机匹配当前部署的显示名称或完整标识，允许同一别名返回多个候选。"""
    rows = available_accounts(db, deployment)
    if not label:
        return rows
    matches = []
    for row in rows:
        key = row["account_id"]
        username = _unseal(row["username"], key + "/name")["name"]
        alias = _unseal(row["alias"], key + "/alias")["alias"] if row["alias"] else None
        if label == username or label == alias:
            matches.append(row)
    return matches


def selected_account(db, deployment, number, create, label=None):
    """仅在真人点名的编号或名称唯一匹配时预选身份。"""
    if number is not None:
        selected = db.execute("""SELECT * FROM deployment_accounts WHERE deployment_id=? AND number=?
                              AND (credentials IS NOT NULL OR session IS NOT NULL)""", (deployment, number)).fetchone()
        if create or label or selected is None:
            raise SiteConfigError("此部署没有指定的可用账号，或指令同时指定了多个身份。")
        return selected
    if label and not create:
        rows = account_matches(db, deployment, label)
        return rows[0] if len(rows) == 1 else None
    return None


def saved_identity(row, *, identifier_only=False):
    """验证码登录仅读取所选账号的标识；密码登录另取已验证且受来源约束的口令。"""
    account = row["account_id"]
    identity = {"username": _unseal(row["username"], account + "/name")["name"]}
    if not identifier_only and row["credentials"] is not None:
        identity.update(_unseal(row["credentials"], account + "/password"))
    return identity


def requested_label(task):
    """在私有处理端取回本次明确点名的标识，解密值不随普通工具结果返回。"""
    return _unseal(task["requested_label"], task["run_id"] + "/label")["label"] if task["requested_label"] else None


def is_contact_label(label):
    """可用邮箱或电话本身作新账号标识，用户点名后此项无需再次询问。"""
    return bool(label and ("@" in label or label.replace(" ", "").replace("-", "").lstrip("+").isdigit()))


def identity_for_username(db, deployment, username):
    """在当前写事务中按完整标识找回身份或分配部署内唯一编号，失败尝试只保留未验证身份。"""
    rows = db.execute("SELECT * FROM deployment_accounts WHERE deployment_id=?", (deployment,)).fetchall()
    for row in rows:
        if _unseal(row["username"], row["account_id"] + "/name")["name"] == username:
            return row
    account = str(uuid4())
    return db.execute("""INSERT INTO deployment_accounts(account_id,deployment_id,username,number)
        SELECT ?,?,?,COALESCE(MAX(number),0)+1 FROM deployment_accounts WHERE deployment_id=? RETURNING *""",
                      (account, deployment, _seal({"name": username}, account + "/name"), deployment)).fetchone()


def card_record(store, db, task):
    """为已绑定的私有卡列出实际授权范围或身份候选，不向对话返回账号与权限内容。"""
    run = task["run_id"]
    fields = _unseal(task["private_fields"], run + "/fields")
    site = db.execute("SELECT site_name FROM site_entries WHERE deployment_id=?", (task["deployment_id"],)).fetchone()
    if fields.get("purpose") == "test_changes":
        return {"status": "input", **fields, "site_name": site[0] if site else None, "environment": task["environment"]}
    if fields.get("purpose") == "receiver":
        # 只比较当前部署、登录来源与用途，不向卡片列出其他历史接收方。
        changed = auth_receivers.receiver_changed(store.db_path, task["deployment_id"], fields)
        return {"status": "input", **fields, "site_name": site[0] if site else None,
                "method": task["selected_method"], "environment": task["environment"], "changed": changed}
    if fields.get("purpose") == "verification_code":
        account = db.execute("SELECT number,alias FROM deployment_accounts WHERE account_id=? AND deployment_id=?",
                             (task["account_id"], task["deployment_id"])).fetchone()
        label = _unseal(account["alias"], task["account_id"] + "/alias")["alias"] if account["alias"] else f"账号 {account['number']}"
        return {"status": "input", "purpose": fields["purpose"], "card_id": fields["card_id"],
                "url": task["login_origin"], "environment": task["environment"], "site_name": site[0] if site else None,
                "account_label": label, "code_error": fields["code_error"], "can_resend": fields["can_resend"]}
    label = requested_label(task)
    if task["account_id"]:
        rows = db.execute("SELECT * FROM deployment_accounts WHERE deployment_id=? AND account_id=?",
                          (task["deployment_id"], task["account_id"])).fetchall()
    else:
        rows = [] if task["new_account"] else account_matches(db, task["deployment_id"], label)
    identity = _unseal(task["identity"], run + "/identity") if task["identity"] else {}
    accounts = []
    for row in rows:
        key = row["account_id"]
        accounts.append({"id": key, "number": row["number"], "label": _unseal(row["username"], key + "/name")["name"],
                         "alias": _unseal(row["alias"], key + "/alias")["alias"] if row["alias"] else None,
                         "has_password": bool(row["credentials"] or (key == task["account_id"] and identity.get("password"))),
                         "last_method": row["last_method"]})
    recommended = max((r for r in rows if r["last_verified"]), key=lambda r: r["last_verified"], default=None)
    methods = fields["methods"]
    return {"status": "input", "purpose": "browser_task", "card_id": fields["card_id"], "url": task["login_origin"],
            "site_name": site[0] if site else None,
            "environment": task["environment"], "methods": methods, "fixed_method": fields["fixed_method"],
            "identifier_step": bool(fields.get("identifier_step")), "explicit_method": bool(task["requested_method"]),
            "unavailable_method": fields.get("unavailable_method"), "selected": task["account_id"], "accounts": accounts,
            "recommended": recommended["account_id"] if recommended else None, "new_account": bool(task["new_account"] or label and not rows),
            "restricted_accounts": bool(label and len(rows) > 1),
            "requested_label": label if not rows and not is_contact_label(label) else None,
            "requested_username": label if not rows and is_contact_label(label) else None,
            "edit_identifier": bool(fields.get("edit_identifier")), "identifier_error": bool(fields.get("identifier_error")),
            "need_password": bool(task["need_password"]), "retry_password": bool(task["need_password"] and not fields.get("identifier_error")),
            "confirm_origin": bool(fields.get("confirm_origin"))}


def queue_identity(store, db, task, data):
    """核对当前卡的方式和身份选择；旧卡、越权账号和错误字段不能提交到当前运行。"""
    run = task["run_id"]
    fields = _unseal(task["private_fields"], run + "/fields")
    if data.get("card_id") != fields["card_id"]:
        raise SiteConfigError("此卡已更新，请打开当前登录卡。")
    method = data.get("method")
    identifier_step = bool(fields.get("identifier_step"))
    if (identifier_step and method is not None or not identifier_step and method not in fields["methods"]
            or fields["fixed_method"] and method != fields["fixed_method"]):
        raise SiteConfigError("请选择当前页面上本次可用的登录方式。")
    account, username, password = (data.get(key) for key in ("account", "username", "password"))
    alias = data.get("alias")
    label = requested_label(task)
    if (method == "verification_code" or identifier_step) and password is not None:
        raise SiteConfigError("验证码登录只需提供手机号或邮箱。")
    if password is not None and (not isinstance(password, str) or not 1 <= len(password) <= 2048):
        raise SiteConfigError("请填写有效的密码。")
    if alias is not None and (not isinstance(alias, str) or not 1 <= len(alias.strip()) <= 80 or account is not None):
        raise SiteConfigError("请为新账号填写有效的显示名称。")
    correcting = bool(fields.get("edit_identifier") and fields["retry"] and fields["username_ref"] and username is not None)
    if correcting:
        if account is not None or alias is not None or not task["account_id"] or task["authenticated"]:
            raise SiteConfigError("请只在当前卡更正本次未验证的账号。")
        if method == "password" and not password:
            raise SiteConfigError("更正账号时请重新确认该账号的密码。")
        # 另一运行可能已验证原身份。最新版本发生变化时拒绝旧卡。
        current = db.execute("""SELECT 1 FROM deployment_accounts WHERE account_id=? AND deployment_id=?
                             AND revision=? AND last_verified IS NULL AND session IS NULL AND credentials IS NULL""",
                             (task["account_id"], task["deployment_id"], task["revision"])).fetchone()
        if not current:
            raise SiteConfigError("原身份已更新，请重新选择身份。")
        label = None
    elif task["account_id"]:
        if account != task["account_id"] or username is not None:
            raise SiteConfigError("请沿用当前任务已选择的身份。")
    else:
        candidates = [] if task["new_account"] else account_matches(db, task["deployment_id"], label)
        if account is not None and (username is not None or not any(r["account_id"] == account for r in candidates)):
            raise SiteConfigError("所选身份不属于本次任务的候选。")
        if account is None and label and candidates:
            raise SiteConfigError("请在与点名身份匹配的账号中选择。")
    if account is None:
        if label and is_contact_label(label):
            if username is not None and username != label:
                raise SiteConfigError("请沿用当前任务已点名的账号。")
            username = label
        if not isinstance(username, str) or not 1 <= len(username.strip()) <= 200:
            raise SiteConfigError("请填写账号、手机号或邮箱。")
        username = username.strip()
        account = identity_for_username(db, task["deployment_id"], username)["account_id"]
        if label and label != username:
            alias = label
    row = db.execute("SELECT * FROM deployment_accounts WHERE account_id=? AND deployment_id=?",
                     (account, task["deployment_id"])).fetchone()
    if not row:
        raise SiteConfigError("此身份不属于当前部署。")
    if correcting:
        # 更正只使用本次手动确认的值，不继承原身份或新身份在其他运行保存的会话和密钥。
        db.execute("""UPDATE browser_tasks SET requested_label=?,account_number=NULL,restored=0,
                   used_identity=0,executed_method=NULL WHERE run_id=?""", (_seal({"label": username}, run + "/label"), run))
    identity = saved_identity(row, identifier_only=correcting or method != "password" or password is not None)
    if not correcting and task["identity"] and row["account_id"] == task["account_id"]:
        pending = _unseal(task["identity"], run + "/identity")
        if method == "password" and "password" in pending:
            identity["password"] = pending["password"]
        if pending.get("alias"):
            identity["alias"] = pending["alias"]
    if password is not None:
        identity["password"] = password
    if method == "password" and (not identity.get("password") or (task["need_password"] and password is None)):
        raise SiteConfigError("请补充本次登录所用的密码。")
    if alias:
        identity["alias"] = alias.strip()
    # “沿用”只针对上次成功的同一方式；真人明确指定一种方式时应实际登录。
    fields["try_session"] = bool(data.get("reuse") is True and not task["requested_method"] and
                                  not task["need_password"] and password is None and not fields.get("confirm_origin")
                                  and row["session"] and row["last_method"] == method)
    identity["login"] = task["login_origin"]
    db.execute("""UPDATE browser_tasks SET account_id=?,revision=?,identity=?,selected_method=?,private_fields=?,
                  phase='ready',need_password=0 WHERE run_id=?""",
               (account, row["revision"], _seal(identity, run + "/identity"), method, _seal(fields, run + "/fields"), run))
    reason = "已选定登录方式和身份，将在原浏览器继续。"
    db.execute("UPDATE runs SET status='running',reason=? WHERE run_id=?", (reason, run))
    store._step(db, run, "waiting", reason, _utc_now())
    return {"run_id": run, "status": "running", "resume_browser": True, "reason": reason}


def input_receipt(store, db, run, fields, receipt):
    """保存本机卡的非敏感回执，区分业务修改与认证，不把业务卡当作登录成功。"""
    fields["receipt"] = receipt
    reason = {"filled": "本机验证码已填写，继续原任务。", "resend": "已请求重新获取验证码。",
              "reobserve": "验证码填写结果待核对，继续观察原页面。",
              "once": "已允许本次认证请求。", "remember": "已在本机记住此用途的认证接收方。",
              "test_once": "仅允许本次约定范围内的测试和恢复。", "test_readonly": "只检查展示，未允许任何业务修改。",
              "test_remember": "已记住测试环境的指定对象、字段和操作范围。",
              "test_review": "已撤下原卡，仅重新核对当前对象和范围。",
              "review": "已取消原请求，仅重新检查当前页面。"}[receipt]
    db.execute("""UPDATE browser_tasks SET phase='ready',private_fields=?,actor_pid=NULL,actor_stamp=NULL
                  WHERE run_id=?""", (_seal(fields, run + "/fields"), run))
    db.execute("UPDATE runs SET status='running',reason=? WHERE run_id=?", (reason, run))
    store._step(db, run, "waiting", reason, _utc_now())
    return {"run_id": run, "status": "running", "resume_browser": True, "reason": reason}


def verify_receiver_card(store, session, run, card_id):
    """先核对卡片和浏览器现场，等待浏览器期间不持有运行库写锁。"""
    from .agent_transport import BrowserTaskError, call_worker
    with store._transaction(mode="ro") as db:
        current = db.execute("""SELECT private_fields,handle FROM browser_tasks
            WHERE run_id=? AND session_id=? AND phase='input'""", (run, session)).fetchone()
    if not current:
        return False
    fields = _unseal(current[0], run + "/fields")
    if (fields.get("purpose") != "receiver" or fields["card_id"] != card_id
            or _utc_now() >= fields["deadline_at"]):
        return False
    try:
        return call_worker(_unseal(current[1], run + "/browser"), "receiver_current", fields=fields)
    except BrowserTaskError:
        return False


def accept_receiver(store, db, task, fields, data, valid):
    """只受理原卡片选择。接收方、用途、身份来源和部署均由可信端取得。"""
    if data.get("card_id") != fields["card_id"]:
        return {"status": "stale_card", "reason": "卡片已更新，请核对最新接收方。"}
    decision = data.get("decision")
    if decision not in ("once", "remember", "review") or data["action"] != "submit":
        raise SiteConfigError("请在本机卡选择本次授权方式。")
    if decision != "review":
        if not valid or task["login_origin"] != fields["source"] or _utc_now() >= fields["deadline_at"]:
            return {"status": "expired", "reason": "页面或请求已失效，未放行。请重新检查页面。"}
        if decision == "remember":
            try:
                auth_receivers.update(store.db_path, task["deployment_id"], task["login_origin"],
                                      fields["target"], fields["use"])
            except (ValueError, OSError):
                return {"status": "save_failed", "reason": "本机无法保存授权。请求尚未发送，可仅允许本次或重试保存。"}
    return input_receipt(store, db, task["run_id"], fields, decision)



def private_task(store, data, run):
    """仅受理当前会话的私有卡。业务测试、接收方和登录决定互不通用。"""
    action, session = data["action"], data["session"]
    if not isinstance(session, str) or not session:
        raise SiteConfigError("当前对话无效。")
    confirm = action == "submit" and data.get("decision") in ("once", "remember")
    valid = confirm and verify_receiver_card(store, session, run, data.get("card_id"))
    valid_test = confirm and not valid and functional_access.verify_card(store, session, run, data.get("card_id"))
    with store._transaction(mode="ro" if action in CARD_READ_ACTIONS else "rw") as db:
        if action in {"receivers", "revoke_receiver"}:
            revoke_id = data.get("rule_id") if action == "revoke_receiver" else None
            if action == "revoke_receiver" and (not isinstance(revoke_id, str) or len(revoke_id) != 64):
                raise SiteConfigError("请选择当前对话的授权。")
            try:
                entries = auth_receivers.session_rules(store.db_path, db, session, revoke_id=revoke_id)
                return {"receivers": entries + functional_access.session_grants(db, session, revoke_id)}
            except (OSError, ValueError):
                raise SiteConfigError("本机授权文件无法读取或更新，请稍后重试。") from None
        if action == "last_browser_target":
            # 仅宿主内部调用。临时入口的密文和摘要均不作为可重开的公开网址返回。
            row = db.execute("""SELECT t.run_id, d.environment, s.site_name, r.kind,
                    CASE WHEN t.phase='manual' THEN t.observation END AS paused_page,
                    CASE WHEN b.entry_key IS NULL THEN d.entry_url END AS entry_url
                FROM browser_tasks t JOIN runs r USING(run_id) JOIN deployments d USING(deployment_id)
                LEFT JOIN site_entries s USING(deployment_id) LEFT JOIN browser_entries b ON b.entry_key=d.entry_url
                WHERE t.session_id=? ORDER BY t.rowid DESC LIMIT 1""", (session,)).fetchone()
            if not row:
                return {}
            target = {key: row[key] for key in ("run_id", "environment", "site_name", "entry_url") if row[key] is not None}
            if row["paused_page"]:
                page = _unseal(row["paused_page"], row["run_id"] + "/page")
                if page.get("render", {}).get("state") == "timed_out":
                    target.update(waiting_for_render=True, run_kind=row["kind"])
            return target
        if action == "pending":
            from .browser_tasks import exploration_row, exploration_unavailable
            rows = db.execute("""SELECT run_id,private_fields FROM browser_tasks WHERE session_id=? AND phase='input'
                               ORDER BY rowid DESC""", (session,))
            for row in rows:
                if not exploration_unavailable(exploration_row(db, row[0])):
                    return {"run": row[0], "card_id": _unseal(row[1], row[0] + "/fields")["card_id"]}
            return None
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
            from .browser_tasks import exploration_row, exploration_unavailable
            if exploration_unavailable(exploration_row(db, run)):
                return {"status": "closed"}
            return ({"status": "bound", "card_id": _unseal(task["private_fields"], run + "/fields")["card_id"]}
                    if task["phase"] == "input" else {"status": "closed"})
        if task["phase"] == "input" and action in {"card", "submit", "resend"}:
            from .browser_tasks import exploration_unavailable, exploration_row
            budget = exploration_row(db, run)
            if exploration_unavailable(budget):
                if budget["test_plan"] is not None:
                    return {"status": "expired", "reason": "测试已停止或到期，未接收输入。可按运行号查看已完成场景。"}
                return {"status": "expired", "reason": "本次探索已停止或已达到上限，未接收输入。可在对话中继续探索，已有发现会保留。"}
            if action == "card":
                result = card_record(store, db, task)
                if budget and budget["deadline_at"]:
                    result["deadline_at"] = min(result.get("deadline_at", budget["deadline_at"]), budget["deadline_at"])
                return result
        if action == "card":
            return {"status": "closed"}
        if action in {"submit", "resend", "receipt"} and task["phase"] not in {"input", "done"}:
            if data.get("card_id") and task["private_fields"]:
                outstanding = _unseal(task["private_fields"], run + "/fields")
                if outstanding["card_id"] != data["card_id"]:
                    return {"status": "stale_card", "reason": "此任务已切换到下一张本机卡。"}
            if task["phase"] == "acting" and task["claim_token"] == data.get("card_id") and task["actor_pid"]:
                if not _owner_exited(task["actor_pid"], task["actor_stamp"]):
                    return {"status": "processing", "reason": "本机正在填写这张验证码卡，请稍后查看回执。"}
            return {"run_id": run, "status": "running", "resume_browser": True, "reason": "私有输入已受理。"}
        if action in {"submit", "resend"} and task["phase"] == "input":
            fields = _unseal(task["private_fields"], run + "/fields")
            if fields.get("purpose") == "test_changes":
                error = functional_access.accept_card(db, task, fields, data, valid_test)
                return error or input_receipt(store, db, run, fields, "test_" + data["decision"])
            if fields.get("purpose") == "receiver":
                return accept_receiver(store, db, task, fields, data, valid)
            if data.get("decision") is not None:
                return {"status": "stale_card", "reason": "原确认卡已经失效。"}
            if fields.get("purpose") != "verification_code":
                if action == "resend" or "code" in data:
                    raise SiteConfigError("只有本次验证码卡可以接收此操作。")
                return queue_identity(store, db, task, data)
            if data.get("card_id") != fields["card_id"]:
                return {"status": "stale_card", "reason": "验证码卡已更新，请使用当前卡片。"}
            if action == "resend":
                if "code" in data or not fields["can_resend"]:
                    raise SiteConfigError("当前卡不能请求重新发送。")
                return input_receipt(store, db, run, fields, "resend")
            code = data.get("code")
            if (fields["code_error"] == "expired" or not isinstance(code, str) or not 1 <= len(code.strip()) <= 64
                    or not code.isprintable() or (fields["digits"] and len(code.strip()) != fields["digits"])):
                raise SiteConfigError("请填写本次有效的验证码，分格验证码的长度须与页面一致。")
            # 先提交独占权，再访问浏览器；其它账号和运行不会等待验证码框的浏览器操作。
            db.execute("""UPDATE browser_tasks SET phase='acting',actor_pid=?,actor_stamp=?,claim_token=?
                          WHERE run_id=?""", (os.getpid(), _process_stamp(os.getpid()), fields["card_id"], run))
            handle = _unseal(task["handle"], run + "/browser")
        elif action == "skip" and task["phase"] == "input":
            if data.get("card_id") != _unseal(task["private_fields"], run + "/fields")["card_id"]:
                raise SiteConfigError("此卡已更新，请打开当前登录卡。")
            from .agent_browser import close_browser, BrowserTaskError
            from .browser_tasks import end_task
            handle = _unseal(task["handle"], run + "/browser")
            receiver = _unseal(task["private_fields"], run + "/fields").get("purpose") == "receiver"
            reason = "已拒绝向该接收方发送认证请求。" if receiver else "已跳过登录，先前的操作可按运行编号查看。"
            end_task(store, db, run, "blocked", "skipped", reason)
        elif task["phase"] == "done":
            return {"run_id": run, "status": "closed", "reason": "本次任务已经结束。"}
        else:
            raise SiteConfigError("当前任务没有等待这项输入。")
    if action == "submit":
        from . import agent_browser
        try:
            agent_browser.fill_code(handle, card_id=fields["card_id"], code=code.strip(), expected_origin=task["login_origin"])
            receipt = "filled"
        except agent_browser.BrowserTaskError:
            # 连接中断可能发生在站点自动提交以后。先观察原页，不重复填写、不重发。
            receipt = "reobserve"
        with store._transaction() as db:
            current = db.execute("SELECT phase,claim_token FROM browser_tasks WHERE run_id=?", (run,)).fetchone()
            if current["phase"] == "acting" and current["claim_token"] == fields["card_id"]:
                return input_receipt(store, db, run, fields, receipt)
            return {"status": "closed", "reason": "本次验证码卡已经更新。"}
    try:
        close_browser(handle)
    except BrowserTaskError:
        pass  # 数据库已关闭该运行，退出的浏览器无法再接受操作。
    return store.get(run)
