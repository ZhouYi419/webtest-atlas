"""把逐步浏览、私有卡和可复用查询关联到同一次 Atlas 运行。"""

import hashlib
import json
import os
import re
from uuid import uuid4

from . import agent_browser as browser
from .browser import PageFailure
from .landing import _origin, canonical_entry
from .site_config import SiteConfigError, _seal, _unseal
from .store import SiteSelectionError, _owner_exited, _process_stamp, _utc_now
from .task_accounts import saved_identity, selected_account


def entry_address(url):
    """规范可公开的入口；含临时参数或敏感路径的完整地址只加密保存，以摘要区分部署。"""
    try:
        address = canonical_entry(url)
        return address, address
    except PageFailure:
        try:
            url = url.strip()
            scheme, host, port = _origin(url)
        except (ValueError, AttributeError):
            raise SiteConfigError("请提供完整的 HTTP 或 HTTPS 网址。") from None
        host = f"[{host}]" if ":" in host else host
        authority = host if port == (443 if scheme == "https" else 80) else f"{host}:{port}"
        digest = hashlib.sha256(url.encode()).hexdigest()
        return f"{scheme}://{authority}/#atlas-entry-{digest}", url


def locate(store, db, url, site_name, environment, login, *, previous_run_id=None):
    """按显式目标或对话已绑定的运行找回部署；只有业务查询可按唯一已学方法复跑。"""
    key, address = entry_address(url) if url else (None, None)
    if previous_run_id is not None:
        if url or site_name:
            raise SiteConfigError("沿用原运行时请直接使用该运行编号；切换站点时请指定新目标。")
        previous = db.execute("""SELECT d.* FROM browser_tasks t JOIN deployments d USING(deployment_id)
                               WHERE t.run_id=? AND t.session_id IS NOT NULL""", (previous_run_id,)).fetchone()
        if not previous:
            raise SiteConfigError("找不到已绑定到对话的原浏览器任务，请指明站点或网址。")
        if environment and previous["environment"] not in ("未指定", environment):
            raise SiteConfigError("指定的环境与原任务不同。切换环境时请直接指定站点和新环境。")
        row = store._resolve_entry(db, previous["entry_url"], environment, login=login)
        if previous["environment"] != "未指定" and row["deployment_id"] != previous["deployment_id"]:
            raise SiteConfigError("原入口的环境归属已经改变，请确认这次要登录的站点。")
    elif site_name:
        row = store._find_site(db, site_name, environment, key)
        if not row and not key and environment:
            previous = store._find_site(db, site_name, None)
            if previous and previous["environment"] == "未指定":
                key = previous["entry_url"]
        if row and key and row["entry_url"] != key:
            if _origin(row["entry_url"]) != _origin(key) or store._current_entry(db, key):
                raise SiteConfigError("这个地址与点名的部署不一致，请核对站点。")
        elif not row and key:
            row = store._bind_site(db, site_name, environment, key, login=login)
        if not row:
            raise SiteConfigError("尚未找到这个站点和环境，请给出入口网址。")
        if login:
            row = store._resolve_entry(db, row["entry_url"], environment, site_name, login=True)
    elif key:
        row = store._resolve_entry(db, key, environment, login=login)
    elif login:
        raise SiteConfigError("请指明要登录的站点或网址。同一对话重试可使用上一次的浏览器运行。")
    else:
        rows = db.execute("""SELECT DISTINCT d.* FROM query_methods m JOIN deployments d USING(deployment_id)
                            WHERE (? IS NULL OR d.environment=?)""", (environment, environment)).fetchall()
        if not rows:
            raise SiteConfigError("请指明要查询的站点或网址。")
        if len(rows) > 1:
            labels = []
            for candidate in rows:
                name = db.execute("SELECT site_name FROM site_entries WHERE deployment_id=?",
                                  (candidate["deployment_id"],)).fetchone()
                label = name[0] if name else candidate["entry_url"].partition("/#atlas-entry-")[0]
                labels.append(f"{label}（{candidate['environment']}）")
            raise SiteSelectionError("ambiguous_site", None, "请选择这次要查询的站点：" + "、".join(labels))
        row = rows[0]
    if address is not None and address != key and key == row["entry_url"]:
        db.execute("""INSERT INTO browser_entries VALUES(?,?) ON CONFLICT(entry_key) DO UPDATE SET address=excluded.address""",
                   (key, _seal({"url": address}, key)))
    if address is None:
        key = row["entry_url"]
        private = db.execute("SELECT address FROM browser_entries WHERE entry_key=?", (key,)).fetchone()
        address = _unseal(private[0], key)["url"] if private else key
    return row, address


def load_knowledge(db, deployment, account):
    """只读该部署的公开方法和选定账号的方法，带回可查证的来源运行。"""
    rows = db.execute("""SELECT source_run,method,actions,verified_at FROM query_methods WHERE deployment_id=?
        AND (account_id IS NULL OR account_id=?) ORDER BY verified_at DESC LIMIT 10""", (deployment, account)).fetchall()
    return [{**dict(row), "actions": json.loads(row["actions"])} for row in rows]


def task_row(db, run):
    """读取运行所属的部署和浏览器阶段；外部仅通过脱敏后的工具结果访问它。"""
    row = db.execute("""SELECT t.*,d.environment,d.entry_url FROM browser_tasks t
                     JOIN deployments d USING(deployment_id) WHERE t.run_id=?""", (run,)).fetchone()
    if not row:
        raise SiteConfigError("找不到这次浏览器任务。")
    return row


def end_task(store, db, run, status, outcome, reason):
    """关闭任务并移除私有连接、临时凭据和页面副本，保留结果和有序步骤。"""
    db.execute("""UPDATE browser_tasks SET phase='done',outcome=?,handle=NULL,identity=NULL,observation=NULL,
               private_fields=NULL,actor_pid=NULL,actor_stamp=NULL WHERE run_id=?""", (outcome, run))
    db.execute("UPDATE runs SET kind=?,status='running' WHERE run_id=?",
               ("login" if status == "authenticated" else "read", run))
    store._finish(db, run, status, reason, None, None)


def start_task(store, url=None, site_name=None, environment=None, login=False, new_account=False, account_number=None,
               *, login_method=None, previous_run_id=None):
    """每个用户任务打开独立浏览器；只为已确定的身份恢复已验证的会话。"""
    if login_method not in {None, "verification_code"} or (login_method and not login):
        raise SiteConfigError("验证码登录需要明确的登录请求。")
    identifier_only = login_method == "verification_code"
    with store._transaction() as db:
        deployment, address = locate(store, db, url, site_name, environment, login, previous_run_id=previous_run_id)
        dep = deployment["deployment_id"]
        account = selected_account(db, dep, account_number, new_account) if login or account_number is not None else None
        identity = saved_identity(account, identifier_only=identifier_only) if account else None
        account_id = account["account_id"] if account else None
        state = None
        if not identifier_only and account and account["session"]:
            state = _unseal(account["session"], account_id + "/session")
        run, _ = store._begin(db, "read", None, "已建立浏览器任务，正在打开站点。")
        db.execute("""INSERT INTO browser_tasks(run_id,deployment_id,phase,account_id,revision,account_number,new_account,used_identity)
                    VALUES(?,?,'opening',?,?,?,?,?)""",
                   (run, dep, account_id, account["revision"] if account else None, account_number, new_account, bool(state)))
        knowledge = load_knowledge(db, dep, account_id)
    handle = None
    try:
        secrets = (identity["username"], identity.get("password")) if identity else ()
        handle, observation = browser.start_browser(address, storage_state=state, secrets=secrets, login_method=login_method)
        with store._transaction() as db:
            db.execute("UPDATE browser_tasks SET phase='active', handle=?, observation=? WHERE run_id=?",
                       (_seal(handle, run + "/browser"), _seal(observation, run + "/page"), run))
            db.execute("UPDATE runs SET owner_pid=?,owner_stamp=? WHERE run_id=?",
                       (handle["pid"], _process_stamp(handle["pid"]), run))
            store._step(db, run, "read", "已打开入口" + ("，已读取所选范围内验证过的查询方法。" if knowledge else "。"), _utc_now())
    except Exception as exc:
        if handle:
            browser.close_browser(handle)
        reason = str(exc) if isinstance(exc, browser.BrowserTaskError) else "浏览器任务未能启动，请检查本机运行环境。"
        with store._transaction() as db:
            end_task(store, db, run, "error", "blocked", reason)
        return store.get(run)
    return {"run_id": run, "status": "running", "environment": deployment["environment"],
            "observation": observation, "knowledge": knowledge}


def claim_action(store, run):
    """一次只执行一个浏览器操作；中断后允许重新观察，重复提交私有输入另行确认。"""
    with store._transaction() as db:
        row = task_row(db, run)
        if row["phase"] == "acting" and _owner_exited(row["actor_pid"], row["actor_stamp"]):
            db.execute("UPDATE browser_tasks SET phase='active',private_fields=NULL WHERE run_id=?", (run,))
            row = task_row(db, run)
        if row["phase"] not in {"active", "ready", "manual"}:
            return row, None
        row = dict(row)
        row["claim_token"] = str(uuid4())
        db.execute("UPDATE browser_tasks SET phase='acting',actor_pid=?,actor_stamp=?,claim_token=? WHERE run_id=?",
                   (os.getpid(), _process_stamp(os.getpid()), row["claim_token"], run))
        return row, _unseal(row["handle"], run + "/browser")


def visible_evidence(observation, evidence):
    """分别核对同一页面上的可见片段，编号、状态和回执可以位于不同控件或行。"""
    fragments = evidence if isinstance(evidence, list) else (evidence or "").splitlines()
    parts = [" ".join(part.split()) for part in fragments if isinstance(part, str) and part.strip()]
    if not parts or sum(map(len, parts)) > 1500:
        raise SiteConfigError("请引用当前页面中的编号、状态或提示等可见文字。不同位置分别放进字符串数组。")
    lines = []
    for line in (observation.get("snapshot") or "").splitlines():
        # 去掉控件引用等观察工具元信息；它们不构成业务证据。
        line = re.sub(r"\s*\[(?:ref=|level=|cursor=)[^\]]+\]", "", line)
        line = re.sub(r'^\s*- [\w-]+(?:\s+|:\s*|$)', "", line)
        content = line.strip().strip('"').strip()
        if content:
            lines.append(" ".join(content.split()))
    page_text = "\n".join([observation.get("title", ""), *lines])
    joined = " ".join(page_text.split())
    if not all(part in joined for part in parts):
        examples = " / ".join(lines[-3:])[:200]
        raise SiteConfigError("有片段与当前页面不符。不同节点分别引用，例如：" + examples)
    return " · ".join(parts)


def credentials(store, row, handle, username_ref, password_ref, retry, environment):
    """在所见登录字段处选取本次身份，来源变化或身份不确定时让私有卡显示真实接收页面。"""
    run = row["run_id"]
    fields = {"username_ref": username_ref, "password_ref": password_ref}
    origin = browser.inspect_private(handle, **fields)
    observation = _unseal(row["observation"], run + "/page")
    identifier_only = observation.get("login_method") == "verification_code"
    fields.update(identifier_only=identifier_only, try_session=not identifier_only and not row["used_identity"] and not retry)
    with store._transaction() as db:
        deployment = store._resolve_entry(db, row["entry_url"], environment, login=True)
        dep = deployment["deployment_id"]
        active = row["account_id"]
        if active and row["deployment_id"] != dep:
            raise SiteConfigError("原身份属于其他环境，请重新开始当前部署的任务。")
        account = (db.execute("SELECT * FROM deployment_accounts WHERE account_id=? AND deployment_id=?",
                              (active, dep)).fetchone() if active else
                   selected_account(db, dep, row["account_number"], bool(row["new_account"])))
        identity = _unseal(row["identity"], run + "/identity") if row["identity"] else None
        if not identity and account:
            identity = saved_identity(account, identifier_only=identifier_only)
            if identifier_only and db.execute("""SELECT 1 FROM browser_tasks WHERE deployment_id=?
                AND account_id=? AND login_origin=? AND authenticated=1 LIMIT 1""", (dep, account["account_id"], origin)).fetchone():
                identity["login"] = origin
        # 卡上批准的来源只准用于这个运行。分步登录可再次指定同来源的下一个字段。
        same = bool(identity and identity.get("login") and _origin(identity["login"]) == _origin(origin))
        take = same and not retry
        phase = "ready" if take else "input"
        db.execute("""UPDATE browser_tasks SET phase=?,deployment_id=?,account_id=?,revision=?,private_fields=?,
            login_origin=?,need_password=?,identity=?,authenticated=0 WHERE run_id=?""",
                   (phase, dep, account["account_id"] if account else None, account["revision"] if account else None,
                    _seal(fields, run + "/fields"), origin, retry and not identifier_only,
                    _seal(identity, run + "/identity") if take else None, run))
        reason = "沿用当前身份填写已观察到的登录字段。" if take else "请在本机卡片确认登录页面并选择或填写身份。"
        db.execute("UPDATE runs SET kind='login',status=?,reason=? WHERE run_id=?",
                   ("running" if take else "waiting", reason, run))
        store._step(db, run, "waiting", reason, _utc_now())
    return (step_task(store, run, "observe") if take else
            {"run_id": run, "status": "waiting", "needs_account_input": True, "reason": reason})


def confirm_identity(store, row, handle, observation, evidence):
    """凭页面证据验证身份访问；用账号版本防止迟到的运行覆盖较新的会话或密码。"""
    proof = visible_evidence(observation, evidence)
    if not row["account_id"] or not row["used_identity"]:
        raise SiteConfigError("请先在当前任务使用已选身份，再核对登录后的页面。")
    state = browser.export_state(handle)
    run, account = row["run_id"], row["account_id"]
    with store._transaction() as db:
        if row["identity"] and not row["authenticated"]:
            identity = _unseal(row["identity"], run + "/identity")
            credentials = None
            if "password" in identity:
                credentials = _seal({"password": identity["password"], "login": identity["login"]}, account + "/password")
            # 验证码证明本次会话，不能改变既有密码或把未使用的密码标成有效。
            db.execute("""UPDATE deployment_accounts SET credentials=COALESCE(?,credentials),session=?,revision=revision+1
                       WHERE account_id=? AND revision=?""",
                       (credentials, _seal(state, account + "/session"), account, row["revision"]))
        db.execute("UPDATE browser_tasks SET authenticated=1 WHERE run_id=?", (run,))
        store._step(db, run, "read", "已核对受保护页面：" + proof, _utc_now())


def record_observation(store, row, observation, *, identity_action=None):
    """替换本次可验证观察，长期动作只记录控件语义，避免保存输入值与临时引用。"""
    run = row["run_id"]
    performed = observation.get("performed") or {}
    with store._transaction() as db:
        actions = json.loads(row["actions"])
        if performed and performed.get("action") in {"click", "fill", "press", "select", "select_tab", "back", "scroll"}:
            semantic = {key: str(performed.get(key, ""))[:180] for key in ("action", "role", "name")}
            actions.append(semantic)
            store._step(db, run, "read", " · ".join(v for v in semantic.values() if v), _utc_now())
        db.execute("""UPDATE browser_tasks SET phase='active',observation=?,actions=?,actor_pid=NULL,
                   used_identity=CASE WHEN ? THEN 1 ELSE used_identity END,
                   actor_stamp=NULL,private_fields=NULL WHERE run_id=?""",
                   (_seal(observation, run + "/page"), json.dumps(actions, ensure_ascii=False), bool(identity_action), run))
        db.execute("UPDATE runs SET status='running',reason=? WHERE run_id=?", ("正在依据当前页面继续执行。", run))
        knowledge = load_knowledge(db, row["deployment_id"], row["account_id"]) if identity_action else None
    result = {"run_id": run, "status": "running", "observation": observation}
    if identity_action:
        result.update(knowledge=knowledge, reason=identity_action)
    return result


def step_task(store, run, action, ref=None, value=None, tab=None, username_ref=None, password_ref=None, environment=None):
    """在原浏览器执行一次观察或交互，让模型依据结果选择下一步。"""
    row, handle = claim_action(store, run)
    if handle is None:
        return store.get(run)
    try:
        if row["phase"] == "ready":
            identity = _unseal(row["identity"], run + "/identity")
            fields = _unseal(row["private_fields"], run + "/fields")
            fields.pop("identifier_only", None)
            if fields.pop("try_session", False) and not row["used_identity"]:
                with store._transaction() as db:
                    saved = db.execute("""SELECT session FROM deployment_accounts WHERE account_id=?
                                       AND deployment_id=?""", (row["account_id"], row["deployment_id"])).fetchone()
                if saved and saved["session"]:
                    state = _unseal(saved["session"], row["account_id"] + "/session")
                    observation = browser.restore_session(handle, storage_state=state,
                                                          secrets=(identity["username"], identity.get("password")))
                    return record_observation(store, row, observation, identity_action="已载入所选账号的登录态，已重开原入口。请核对页面再继续。")
            observation = browser.fill_private(handle, **fields, username=identity["username"], password=identity.get("password"),
                                               expected_origin=row["login_origin"])
            return record_observation(store, row, observation, identity_action="已在本机填写指定字段，请依据当前页面继续原任务。")
        if action in {"credentials", "retry_credentials"}:
            if action == "retry_credentials":
                visible_evidence(_unseal(row["observation"], run + "/page"), value)
            return credentials(store, row, handle, username_ref, password_ref, action == "retry_credentials", environment)
        if action == "wait_for_user":
            with store._transaction() as db:
                reason = "请在此任务的浏览器完成页面要求的本人验证，随后在原对话说继续。"
                db.execute("UPDATE browser_tasks SET phase='manual' WHERE run_id=?", (run,))
                db.execute("UPDATE runs SET kind='login',status='waiting',reason=? WHERE run_id=?", (reason, run))
                store._step(db, run, "waiting", reason, _utc_now())
            return store.get(run)
        if action == "confirm_login":
            observation = browser.browser_action(handle, "observe")
            confirm_identity(store, row, handle, observation, value)
            observation.pop("performed", None)
        else:
            observation = browser.browser_action(handle, action, ref=ref, value=value, tab=tab)
        return record_observation(store, row, observation)
    finally:
        # 操作若抛错或发生环境追问，保留现场；不能自动重复一次可能已执行的点击或填写。
        with store._transaction() as db:
            db.execute("""UPDATE browser_tasks SET phase='active',actor_pid=NULL,actor_stamp=NULL
                       WHERE run_id=? AND phase='acting' AND claim_token=?""", (run, row["claim_token"]))


def finish_task(store, run, outcome, evidence, method=None, auth_evidence=None):
    """用最近页面的实际证据结案，只将成功走通的只读查询按访问身份保存给新任务。"""
    statuses = {"found": "read", "empty": "read", "denied": "blocked", "invalid_credentials": "blocked", "mismatch": "blocked",
                "authenticated": "authenticated", "blocked": "blocked"}
    if outcome not in statuses:
        raise SiteConfigError("请选择实际查询或登录结果。")
    row, handle = claim_action(store, run)
    if handle is None:
        return store.get(run)
    run_closed = False
    try:
        if row["phase"] == "ready":
            raise SiteConfigError("卡片已提交，请先观察原运行并继续填写。")
        observation = (browser.browser_action(handle, "observe") if row["phase"] == "manual" else
                       _unseal(row["observation"], run + "/page"))
        proof = visible_evidence(observation, evidence)
        if not row["authenticated"] and outcome == "authenticated":
            confirm_identity(store, row, handle, observation, auth_evidence or evidence)
        elif not row["authenticated"] and auth_evidence and row["used_identity"]:
            try:
                visible_evidence(observation, auth_evidence)
            except SiteConfigError:
                # 可核对的查询仍可交付；上一页的登录提示不能证明当前观察中的身份。
                pass
            else:
                confirm_identity(store, row, handle, observation, auth_evidence)
        if not method and outcome in {"found", "empty"}:
            actions = json.loads(row["actions"])
            if any(item["action"] in {"fill", "select"} for item in actions):
                method = "按已验证的操作打开查询，填入本次条件并从结果页核对。"
        if method and outcome in {"found", "empty"}:
            if len(method) > 800:
                raise SiteConfigError("请用简短文字说明查询入口、条件与读结果的方法。")
            method = browser.clean_method(handle, method)
        reason = {"found": "查到记录", "empty": "查询无结果", "denied": "当前身份无权访问", "invalid_credentials": "站点拒绝了登录凭据",
                  "mismatch": "实际结果与预期不符", "authenticated": "已进入受保护页面", "blocked": "任务受阻"}[outcome]
        with store._transaction() as db:
            if method and outcome in {"found", "empty"}:
                db.execute("""INSERT INTO query_methods(source_run,deployment_id,account_id,method,actions,verified_at)
                            VALUES(?,?,?,?,?,?)""", (run, row["deployment_id"], row["account_id"], method,
                                                     row["actions"], _utc_now()))
            end_task(store, db, run, statuses[outcome], outcome, reason + "：" + proof)
        run_closed = True
    finally:
        if run_closed:
            browser.close_browser(handle)
        else:
            with store._transaction() as db:
                db.execute("""UPDATE browser_tasks SET phase=?,actor_pid=NULL,actor_stamp=NULL
                           WHERE run_id=? AND phase='acting' AND claim_token=?""", (row["phase"], run, row["claim_token"]))
    return store.get(run)
