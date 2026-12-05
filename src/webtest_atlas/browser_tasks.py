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
from .task_accounts import LOGIN_METHODS, code_receipt, identity_for_username, is_contact_label, requested_label, saved_identity, selected_account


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


def claim_identity(db, reference_id, deployment, address, login_method):
    """在建运行的事务中领取本机身份。混输密码须匹配原指令的完整入口、站名及环境。"""
    from .private_account_refs import consume_account_ref

    reference = consume_account_ref(db, reference_id)
    username = reference["identifier"]
    if "password" not in reference:
        return username, None
    target_url = reference.get("entry_url")
    target_site = reference.get("site_name")
    target_env = reference.get("environment")
    # 只校验原消息实际指定的目标；完整路径可区分同源下的两个部署。拒绝时整笔事务回滚，引用仍可按原目标使用。
    mismatch = SiteConfigError("本次本机凭据与所选登录目标不符，请按原指令选择站点与环境。")
    if not (target_url or target_site) or login_method == "verification_code":
        raise mismatch
    if target_url and entry_address(target_url)[0] != entry_address(address)[0]:
        raise mismatch
    if target_env and target_env != deployment["environment"]:
        raise mismatch
    if target_site and not db.execute("SELECT 1 FROM site_entries WHERE deployment_id=? AND site_name=?",
                                      (deployment["deployment_id"], target_site)).fetchone():
        raise mismatch
    return username, {"username": username, "password": reference["password"]}


def deployment_candidates(db, environment, *, deployment_id=None, learned_only=False):
    """按当前入口归属读取登记的部署；无目标的查询复跑另外限定到已学过的部署。"""
    return db.execute("""SELECT d.*,s.site_name FROM deployments d
        LEFT JOIN site_entries s USING(deployment_id)
        LEFT JOIN entry_environments e ON e.entry_url=d.entry_url
        WHERE (e.deployment_id=d.deployment_id OR
               (e.entry_url IS NULL AND (s.site_name IS NOT NULL OR ?) AND d.environment='未指定'))
          AND (? IS NULL OR d.environment=?) AND (? IS NULL OR d.deployment_id=?)
          AND (NOT ? OR EXISTS(SELECT 1 FROM query_methods m WHERE m.deployment_id=d.deployment_id))
        ORDER BY COALESCE(s.site_name,d.entry_url) COLLATE NOCASE,d.environment,d.deployment_id""",
        (learned_only or deployment_id is not None, environment, environment, deployment_id, deployment_id, learned_only)).fetchall()


def public_targets(rows):
    """构建单选卡和多站任务共用的部署清单；私有网址只公开主机及可区分的部署短号。"""
    targets = []
    for row in rows:
        name = row["site_name"]
        address, marker, _ = row["entry_url"].partition("/#atlas-entry-")
        display = name or (f"{address} · {row['deployment_id'][:8]}" if marker else address)
        targets.append({"deployment_id": row["deployment_id"], "site_name": name, "environment": row["environment"],
                        "label": f"{display}（{row['environment']}）"})
    return targets


def locate(store, db, url, site_name, environment, login, *, previous_run_id=None, deployment_id=None):
    """按选中的部署、明确目标、当前环境或已绑定运行找回本次浏览器入口。"""
    key, address = entry_address(url) if url else (None, None)
    if deployment_id is not None:
        if url or site_name or previous_run_id:
            raise SiteConfigError("选择部署后请只传该部署编号和原任务的环境。")
        rows = deployment_candidates(db, environment, deployment_id=deployment_id)
        if not rows:
            raise SiteConfigError("这个部署已无法按原环境找回，请重新选择站点。")
        row = rows[0]
    elif previous_run_id is not None:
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
    elif login and not environment:
        raise SiteConfigError("请指明要登录的站点或网址。同一对话重试可使用上一次的浏览器运行。")
    else:
        rows = deployment_candidates(db, environment, learned_only=not environment)
        if not rows:
            raise SiteConfigError(f"尚未登记{environment}的站点，请提供入口网址。" if environment else "请指明要查询的站点或网址。")
        if len(rows) > 1:
            raise SiteSelectionError("ambiguous_site", None, "请用站点单选卡选择本次要访问的部署。", targets=public_targets(rows))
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


def render_feedback(observation):
    """把工作进程的实际等待时间及页面状态转成可公开的诊断，不以标题推断登录或失败。"""
    render = observation.get("render", {})
    state = render.get("state")
    seconds = render.get("waited_seconds", 0)
    if state in {"loading", "timed_out"}:
        if render.get("signal") == "human_verification":
            if state == "timed_out":
                return f"原窗口仍在等待本人验证，已等待 {seconds} 秒。完成后回复“继续”可接着办理，也可回复“结束等待”。"
            return "站点正在等待本人验证。请按原窗口的提示操作，Atlas 会在验证结束后继续办理。"
        if render.get("signal") == "otp_input":
            if state == "timed_out":
                return f"已操作获取验证码，等了 {seconds} 秒仍未能确定可填写的验证码框。已保留原窗口。可回复“继续”等待，或回复“结束等待”。"
            return f"已操作获取验证码，正在原表单等候可填写的验证码框（{seconds} 秒）。请用 observe 继续。"
        seen = "当前仅见加载提示" if render.get("signal") == "loading_indicator" else "尚未看到可操作控件或可读正文"
        if state == "timed_out":
            return f"等待页面已达 {seconds} 秒，{seen}。已保留原窗口。可回复“继续”等待，或回复“结束等待”。"
        return f"等待页面 {seconds} 秒，{seen}。请用 observe 继续在原窗口等待。"
    if seconds and state == "ready":
        return f"等待约 {seconds} 秒后已读到页面内容。"
    return None


def save_render_progress(store, db, run, observation, paused):
    """把可继续的加载状态与等待实耗一起写进运行历史，公开读取保留原有运行类型。"""
    feedback = render_feedback(observation)
    status = db.execute("""UPDATE runs SET status=CASE WHEN ? AND kind='login' THEN 'waiting' ELSE 'running' END,
        reason=? WHERE run_id=? RETURNING status""", (paused, feedback or "正在依据当前页面继续执行。", run)).fetchone()[0]
    if feedback:
        store._step(db, run, "waiting" if paused else "read", feedback, _utc_now())
    return status, feedback


def start_task(store, url=None, site_name=None, environment=None, login=False, new_account=False, account_number=None,
               *, login_method=None, previous_run_id=None, account_label=None, account_ref=None,
               deployment_id=None, all_sites=False, site_names=None):
    """每个用户任务打开独立浏览器；只为已确定的身份恢复已验证的会话。"""
    if login_method is not None and (login_method not in LOGIN_METHODS or not login):
        raise SiteConfigError("请为明确的登录请求指定密码或验证码方式。")
    if account_label is not None and (not isinstance(account_label, str) or not 1 <= len(account_label.strip()) <= 200
                                      or new_account or account_number is not None):
        raise SiteConfigError("请只指定一个明确的账号标识或编号。")
    if account_ref is not None and (account_label is not None or account_number is not None or new_account):
        raise SiteConfigError("请只指定一个账号。")
    label = account_label.strip() if account_label else None
    with store._transaction() as db:
        if site_names is not None and not all_sites:
            raise SiteConfigError("多站点清单需与 all_sites 同时使用。")
        if all_sites:
            if not environment or url or site_name or previous_run_id or deployment_id or account_ref:
                raise SiteConfigError("多站任务请指定一个环境和可选的站名列表，每个部署单独选择身份。")
            rows = deployment_candidates(db, environment)
            missing = []
            if site_names is not None:
                if len(set(name.casefold() for name in site_names)) != len(site_names) or len(site_names) < 2:
                    raise SiteConfigError("请提供至少两个不同的站名。")
                by_name = {row["site_name"].casefold(): row for row in rows if row["site_name"]}
                rows = [by_name[name.casefold()] for name in site_names if name.casefold() in by_name]
                missing = [name for name in site_names if name.casefold() not in by_name]
            return {"status": "site_targets", "targets": public_targets(rows), "missing_sites": missing,
                    "reason": "依次按 deployment_id 发起各站的原任务，分别核实结果。未登记的站点列入单独的阻塞项。"}
        deployment, address = locate(store, db, url, site_name, environment, login, previous_run_id=previous_run_id,
                                     deployment_id=deployment_id)
        dep = deployment["deployment_id"]
        registered = db.execute("SELECT site_name FROM site_entries WHERE deployment_id=?", (dep,)).fetchone()
        supplied = None
        if account_ref is not None:
            label, supplied = claim_identity(db, account_ref, deployment, address, login_method)
            if supplied:
                login_method = "password"
        account = (identity_for_username(db, dep, label) if supplied else
                   selected_account(db, dep, account_number, new_account, label))
        account_id = account["account_id"] if account else None
        state = None
        # 主动登录先观察本次可选方式。按指定身份执行业务查询时可直接尝试有效会话。
        if not login and not login_method and account and account["session"]:
            state = _unseal(account["session"], account_id + "/session")
        identity = supplied or (saved_identity(account, identifier_only=True) if account else None)
        run, _ = store._begin(db, "login" if login else "read", None, "已建立浏览器任务，正在打开站点。")
        db.execute("""INSERT INTO browser_tasks(run_id,deployment_id,phase,account_id,revision,account_number,new_account,
                    used_identity,requested_method,requested_label,restored,identity) VALUES(?,?,'opening',?,?,?,?,?,?,?,?,?)""",
                   (run, dep, account_id, account["revision"] if account else None, account_number, new_account, bool(state),
                    login_method, _seal({"label": label}, run + "/label") if label else None, bool(state),
                    _seal(supplied, run + "/identity") if supplied else None))
        knowledge = load_knowledge(db, dep, account_id)
    handle = None
    try:
        private_values = identity or {}
        secrets = tuple(value for value in (label, private_values.get("username"), private_values.get("password")) if value)
        handle, observation = browser.start_browser(address, storage_state=state, secrets=secrets, login_method=login_method)
        paused = observation.get("render", {}).get("state") == "timed_out"
        with store._transaction() as db:
            db.execute("UPDATE browser_tasks SET phase=?, handle=?, observation=? WHERE run_id=?",
                       ("manual" if paused else "active", _seal(handle, run + "/browser"), _seal(observation, run + "/page"), run))
            db.execute("UPDATE runs SET owner_pid=?,owner_stamp=? WHERE run_id=?",
                       (handle["pid"], _process_stamp(handle["pid"]), run))
            store._step(db, run, "read", "已打开入口" + ("，已读取所选范围内验证过的查询方法。" if knowledge else "。"), _utc_now())
            status, feedback = save_render_progress(store, db, run, observation, paused)
    except Exception as exc:
        if handle:
            browser.close_browser(handle)
        reason = str(exc) if isinstance(exc, browser.BrowserTaskError) else "浏览器任务未能启动，请检查本机运行环境。"
        with store._transaction() as db:
            end_task(store, db, run, "error", "blocked", reason)
        result = store.get(run)
        if registered:
            result["site_name"] = registered["site_name"]
        return result
    result = {"run_id": run, "status": status, "deployment_id": dep, "environment": deployment["environment"],
              "observation": observation, "knowledge": knowledge}
    if registered:
        result["site_name"] = registered["site_name"]
    if observation.get("human_verification"):
        result["needs_human_verification"] = True
    if paused:
        result["waiting_for_render"] = True
    if feedback:
        result["reason"] = feedback
    return result


def claim_action(store, run, *, resend_code=False):
    """一次只执行一个浏览器操作；中断后允许重新观察，重复提交私有输入另行确认。"""
    with store._transaction() as db:
        row = task_row(db, run)
        if row["phase"] == "acting" and _owner_exited(row["actor_pid"], row["actor_stamp"]):
            previous = _unseal(row["private_fields"], run + "/fields") if row["private_fields"] else {}
            if previous.get("purpose") == "verification_code" and previous["card_id"] == row["claim_token"]:
                code_receipt(store, db, run, previous, "reobserve")
            else:
                db.execute("UPDATE browser_tasks SET phase='active',private_fields=NULL WHERE run_id=?", (run,))
            row = task_row(db, run)
        if row["phase"] == "input" and resend_code:
            # DSH 已核实原话明确要求重发。只在验证码卡等候时让这一次操作继续。
            waiting = _unseal(row["private_fields"], run + "/fields")
            if waiting.get("purpose") != "verification_code" or not waiting["can_resend"]:
                return row, None
        elif row["phase"] not in {"active", "ready", "manual"}:
            return row, None
        row = dict(row)
        row["claim_token"] = str(uuid4())
        db.execute("UPDATE browser_tasks SET phase='acting',actor_pid=?,actor_stamp=?,claim_token=? WHERE run_id=?",
                   (os.getpid(), _process_stamp(os.getpid()), row["claim_token"], run))
        return row, _unseal(row["handle"], run + "/browser")


def visible_evidence(observation, evidence, *, include_title=True):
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
    if include_title:
        lines.insert(0, observation.get("title", ""))
    http_status = observation.get("render", {}).get("http_status")
    if isinstance(http_status, int) and 400 <= http_status <= 599:
        lines.append(f"HTTP {http_status}")
    page_text = "\n".join(lines)
    joined = " ".join(page_text.split())
    if not all(part in joined for part in parts):
        examples = " / ".join(lines[-3:])[:200]
        raise SiteConfigError("有片段与当前页面不符。不同节点分别引用，例如：" + examples)
    return " · ".join(parts)


def choose_login(store, row, handle, environment, *, username_ref=None, password_ref=None, retry=False, method_refs=None):
    """以真实页面提供的方式和已点名身份决定能否直接继续，缺项只用一张当前运行的私有卡。"""
    run = row["run_id"]
    options = browser.login_options(handle, method_refs=method_refs)
    methods = list(options["methods"])
    fields = {"username_ref": username_ref, "password_ref": password_ref}
    has_fields = bool(username_ref or password_ref)
    origin = browser.inspect_private(handle, **fields) if has_fields else options["origin"]
    desired = row["selected_method"] or row["requested_method"]
    active_method = "password" if password_ref else options.get("active_method")
    if password_ref and "password" not in methods:
        methods.append("password")
    if options.get("more_options") and (not desired or desired not in methods) and not retry:
        raise SiteConfigError("请先展开当前页面的其他登录方式，重新观察后再选择。")
    identifier_step = not methods and bool(username_ref) and not password_ref
    if not methods and not identifier_step:
        raise SiteConfigError("当前页面还未显示登录方式。如果页面先收账号，请用 credentials 指明账号框；也可以展开实际入口并用 method_refs 指明可见方式。")
    if not origin:
        raise SiteConfigError("请先打开实际登录页面，再选择本次方式。")
    fixed_method = desired if desired in methods else methods[0] if len(methods) == 1 else None
    unavailable = desired if desired and desired not in methods and not identifier_step else None
    with store._transaction() as db:
        deployment = store._resolve_entry(db, row["entry_url"], environment, login=True)
        dep = deployment["deployment_id"]
        if row["account_id"] and row["deployment_id"] != dep:
            raise SiteConfigError("原身份属于其他环境，请重新开始当前部署的任务。")
        label = requested_label(row)
        account = (db.execute("SELECT * FROM deployment_accounts WHERE account_id=? AND deployment_id=?",
                              (row["account_id"], dep)).fetchone() if row["account_id"] else
                   selected_account(db, dep, row["account_number"], bool(row["new_account"]), label))
        if account is None and is_contact_label(label):
            account = identity_for_username(db, dep, label)
        identity = _unseal(row["identity"], run + "/identity") if row["identity"] else None
        if identity and fixed_method == "verification_code":
            identity.pop("password", None)
        if account and (fixed_method or identifier_step):
            if not identity:
                identity = saved_identity(account, identifier_only=fixed_method != "password")
            elif fixed_method == "password" and not identity.get("password") and account["credentials"]:
                identity.update(saved_identity(account))
        prior_origin = identity.get("login") if identity else None
        if account and not prior_origin:
            known = db.execute("""SELECT 1 FROM browser_tasks WHERE deployment_id=? AND account_id=?
                AND login_origin=? AND authenticated=1 LIMIT 1""", (dep, account["account_id"], origin)).fetchone()
            if known or _origin(origin) == _origin(row["entry_url"]):
                prior_origin = origin
        same = bool(prior_origin and _origin(prior_origin) == _origin(origin))
        sufficient = identity and (identifier_step or fixed_method == "verification_code" or fixed_method == "password" and identity.get("password"))
        direct = bool(sufficient and same and not retry and not unavailable)
        card_fields = {**fields, "methods": methods, "fixed_method": fixed_method, "card_id": str(uuid4()), "identifier_step": identifier_step,
                       "field_method": active_method or (methods[0] if len(methods) == 1 else None),
                       "unavailable_method": unavailable, "confirm_origin": bool(account and not same),
                       "try_session": bool(direct and not row["requested_method"] and not row["selected_method"]
                                           and len(methods) == 1 and account["last_method"] == fixed_method and account["session"])}
        if direct:
            identity["login"] = origin
        db.execute("""UPDATE browser_tasks SET phase=?,deployment_id=?,account_id=?,revision=?,private_fields=?,
            login_origin=?,need_password=?,identity=?,selected_method=?,authenticated=0,
            used_identity=CASE WHEN ? THEN 0 ELSE used_identity END,
            executed_method=CASE WHEN ? THEN NULL ELSE executed_method END WHERE run_id=?""",
                   ("ready" if direct else "input", dep, account["account_id"] if account else None,
                    row["revision"] if row["identity"] else account["revision"] if account else None, _seal(card_fields, run + "/fields"), origin,
                    retry and fixed_method == "password", _seal(identity, run + "/identity") if identity else None,
                    fixed_method if direct else row["selected_method"], retry or unavailable is not None, retry or unavailable is not None, run))
        reason = "沿用本次身份与已确定的登录方式。" if direct else "请在本机卡确认本次登录方式与账号。"
        db.execute("UPDATE runs SET kind='login',status=?,reason=? WHERE run_id=?", ("running" if direct else "waiting", reason, run))
        store._step(db, run, "waiting", reason, _utc_now())
    if direct:
        return step_task(store, run, "observe")
    return {"run_id": run, "status": "waiting", "needs_account_input": True, "reason": reason}


def confirm_identity(store, row, handle, observation, evidence):
    """凭页面证据验证身份访问；用账号版本防止迟到的运行覆盖较新的会话或密码。"""
    proof = visible_evidence(observation, evidence)
    if not row["account_id"] or not row["used_identity"]:
        raise SiteConfigError("请先在当前任务使用已选身份，再核对登录后的页面。")
    state = browser.export_state(handle)
    run, account = row["run_id"], row["account_id"]
    with store._transaction() as db:
        if row["identity"] and not row["authenticated"] and not row["restored"] and row["executed_method"]:
            identity = _unseal(row["identity"], run + "/identity")
            credentials = None
            if row["executed_method"] == "password" and "password" in identity:
                credentials = _seal({"password": identity["password"], "login": identity["login"]}, account + "/password")
            alias = _seal({"alias": identity["alias"]}, account + "/alias") if identity.get("alias") else None
            # 仅写入实际使用的方式。验证码或会话复用不能证明旧密码有效。
            db.execute("""UPDATE deployment_accounts SET credentials=COALESCE(?,credentials),session=?,revision=revision+1,
                       alias=COALESCE(?,alias),last_method=?,last_verified=?,last_run=? WHERE account_id=? AND revision=?""",
                       (credentials, _seal(state, account + "/session"), alias, row["executed_method"], _utc_now(), run,
                        account, row["revision"]))
        db.execute("UPDATE browser_tasks SET authenticated=1 WHERE run_id=?", (run,))
        store._step(db, run, "read", "已核对受保护页面：" + proof, _utc_now())


def code_error_kind(proof):
    """把页面明确表示的过期或错误映射到本机卡提示，不把页面原文抄进卡片。"""
    if re.search(r"过期|失效|expired", proof, re.I):
        return "expired"
    if re.search(r"错误|不正确|无效|不匹配|incorrect|invalid|wrong|mismatch", proof, re.I):
        return "invalid"
    return None


def prepare_code_card(row, handle, refs, observation, evidence=None):
    """核实接收本次验证码的页面和控件，把浏览器绑定转换为当前身份的一张卡。"""
    if not row["account_id"] or not row["used_identity"] or not row["login_origin"]:
        raise SiteConfigError("请先在当前浏览器使用本次已选择的登录身份。")
    if observation.get("human_verification"):
        raise SiteConfigError("原窗口仍显示本人验证，请在当前运行观察验证结果。")
    if observation.get("otp_input", {}).get("state") == "send_error":
        raise SiteConfigError("页面提示获取验证码失败，请先处理站点提示。")
    error = code_error_kind(visible_evidence(observation, evidence)) if evidence else None
    can_resend = bool(observation.get("code_request_control") or observation.get("code_requested"))
    if observation.get("code_request_available") and not observation.get("code_requested") and not error and not re.search(
        r"已发送|已发至|已向.{0,30}发送|请查收|重新发送|\bresend\b|\bsent\b",
        observation["snapshot"], re.I,
    ):
        raise SiteConfigError("请先根据当前页面操作发码，再请求本机验证码卡。")
    card_id = str(uuid4())
    origin = browser.inspect_code(handle, refs=refs, card_id=card_id, expected_origin=row["login_origin"])
    if origin != row["login_origin"]:
        raise SiteConfigError("验证码框所在的登录来源已改变，请重新核对当前页面。")
    return {"purpose": "verification_code", "card_id": card_id, "code_error": error,
            "can_resend": can_resend, "digits": len(refs) if len(refs) > 1 else None}


def open_code_card(store, db, run, fields):
    """在当前事务中登记等码及卡片，使发码动作、运行状态和同一对话的私有卡同时可见。"""
    reason = "请在当前对话的本机卡填写验证码，Atlas 将继续处理登录。"
    db.execute("""UPDATE browser_tasks SET phase='input',private_fields=?,actor_pid=NULL,actor_stamp=NULL
               WHERE run_id=?""", (_seal(fields, run + "/fields"), run))
    db.execute("UPDATE runs SET kind='login',status='waiting',reason=? WHERE run_id=?", (reason, run))
    store._step(db, run, "waiting", reason, _utc_now())
    return {"run_id": run, "status": "waiting", "needs_account_input": True, "needs_verification_code": True, "reason": reason}


def waiting_input_result(row):
    """重复观察或尝试结案时交回已打开的同一张卡，保留宿主等待验证码的状态。"""
    fields = _unseal(row["private_fields"], row["run_id"] + "/fields")
    result = {"run_id": row["run_id"], "status": "waiting", "needs_account_input": True,
              "reason": "请在当前对话的本机卡补齐所需输入。"}
    if fields.get("purpose") == "verification_code":
        result.update(needs_verification_code=True, reason="验证码卡已打开，请在当前对话的本机卡输入收到的验证码。")
    return result


def request_code(store, row, handle, refs, evidence=None, *, observation=None):
    """显式选框、站点自动发码或错误码更正时，也通过同一本机入口开卡。"""
    run = row["run_id"]
    if observation is None:
        observation = _unseal(row["observation"], run + "/page")
    fields = prepare_code_card(row, handle, refs, observation, evidence)
    with store._transaction() as db:
        return open_code_card(store, db, run, fields)


def record_observation(store, row, observation, *, identity_action=None, executed_method=None, restored=False,
                       resend_requested=False):
    """替换本次可验证观察，长期动作只记录控件语义，避免保存输入值与临时引用。"""
    run = row["run_id"]
    performed = observation.get("performed") or {}
    otp = {} if observation.get("human_verification") or resend_requested else observation.get("otp_input", {})
    fields = None
    if otp.get("state") == "ready":
        try:
            fields = prepare_code_card(row, _unseal(row["handle"], run + "/browser"), otp["refs"], observation)
        except browser.BrowserTaskError:
            # 快照之后站点可替换字段。只重新观察原表单，不重复刚执行的发码操作。
            otp = {**otp, "state": "waiting"}
            observation = {**observation, "otp_input": otp}
    if otp.get("state") == "waiting":
        # 表单其他控件可能已就绪。此处等待的是发码后能接收私有输入的验证码框。
        seconds = otp.get("waited_seconds", 0)
        observation = {**observation, "render": {"state": "timed_out" if seconds >= 20 else "loading",
                                                 "signal": "otp_input", "waited_seconds": seconds}}
    render = observation.get("render", {})
    paused = render.get("state") == "timed_out"
    deferred = resend_requested and render.get("state") in {"loading", "timed_out"}
    with store._transaction() as db:
        actions = json.loads(row["actions"])
        if performed and performed.get("action") in {"click", "fill", "press", "select", "select_tab", "back", "scroll", "resend_code", "set_slider"}:
            semantic = {key: str(performed.get(key, ""))[:180] for key in ("action", "role", "name")}
            actions.append(semantic)
            store._step(db, run, "read", " · ".join(v for v in semantic.values() if v), _utc_now())
        db.execute("""UPDATE browser_tasks SET phase=?,observation=?,actions=?,actor_pid=NULL,
                   used_identity=CASE WHEN ? THEN 1 ELSE used_identity END,
                   actor_stamp=NULL,private_fields=?,executed_method=COALESCE(?,executed_method),
                   restored=CASE WHEN ? THEN ? ELSE restored END WHERE run_id=?""",
                   ("manual" if paused else "active", _seal(observation, run + "/page"), json.dumps(actions, ensure_ascii=False), bool(identity_action),
                    row["private_fields"] if deferred else None, executed_method, bool(identity_action), restored, run))
        if fields:
            return open_code_card(store, db, run, fields)
        status, feedback = save_render_progress(store, db, run, observation, paused)
        if otp.get("state") == "send_error":
            feedback = "页面提示“" + otp.get("reason", "获取验证码失败") + "”。请依据当前表单提示继续。"
            db.execute("UPDATE runs SET reason=? WHERE run_id=?", (feedback, run))
            store._step(db, run, "read", feedback, _utc_now())
        knowledge = load_knowledge(db, row["deployment_id"], row["account_id"]) if identity_action else None
    result = {"run_id": run, "status": status, "observation": observation}
    if observation.get("human_verification"):
        result["needs_human_verification"] = True
    if paused:
        result["waiting_for_render"] = True
    if identity_action:
        result.update(knowledge=knowledge, reason=identity_action)
    if feedback:
        result["reason"] = feedback if not identity_action else identity_action + feedback
    if resend_requested and not deferred:
        result.update(code_resend_requested=True, reason="用户已在本机卡请求重发。请核对当前发码控件，用 resend_code 重发一次。")
    return result


def handle_render_wait(store, row, handle, action):
    """加载阶段只等原页面，不重放点击、凭据或提交。等满后由真人决定继续或结束。"""
    if not row["observation"] or row["phase"] in {"input", "ready"}:
        return None
    previous = _unseal(row["observation"], row["run_id"] + "/page")
    render = previous.get("render", {})
    run = row["run_id"]
    if render.get("state") not in {"loading", "timed_out"}:
        if action in {"continue_render", "cancel_render"}:
            raise SiteConfigError("当前运行没有暂停等待页面，请依据最新观察继续。")
        return None
    paused = render["state"] == "timed_out"
    if action == "cancel_render" and paused:
        with store._transaction() as db:
            end_task(store, db, run, "blocked", "skipped", "用户已结束等待页面。")
        browser.close_browser(handle)
        return store.get(run)
    if paused and action != "continue_render":
        result = store.get(run)
        waiting = {"run_id": run, "status": result["status"], "waiting_for_render": True, "reason": render_feedback(previous)}
        if previous.get("human_verification"):
            waiting["needs_human_verification"] = True
        return waiting
    current = browser.wait_for_render(handle, restart=paused)
    # 已确认的重发遇到本人验证时，保留本机回执直到原窗口可以继续。
    receipt = _unseal(row["private_fields"], run + "/fields") if row["private_fields"] else {}
    result = record_observation(store, row, current, resend_requested=receipt.get("receipt") == "resend")
    page = result.get("observation", {})
    if (page.get("render", {}).get("state") == "ready" and page.get("otp_input", {}).get("state") != "send_error"
            and not result.get("code_resend_requested") and action not in {"observe", "continue_render"}):
        result["reason"] = "页面已就绪。请根据这次观察的正文和控件继续原任务。"
    return result


def step_task(store, run, action, ref=None, value=None, tab=None, username_ref=None, password_ref=None, environment=None,
              *, method_refs=None, code_refs=None):
    """在原浏览器执行一次观察或交互，让模型依据结果选择下一步。"""
    row, handle = claim_action(store, run, resend_code=action == "resend_code")
    if handle is None:
        if row["phase"] == "input":
            return waiting_input_result(row)
        return store.get(run)
    fallback_phase = "input" if row["phase"] == "input" else "active"
    try:
        if row["phase"] == "manual":
            fallback_phase = "manual"
        pending = handle_render_wait(store, row, handle, action)
        if pending is not None:
            return pending
        if row["phase"] == "ready":
            fields = _unseal(row["private_fields"], run + "/fields")
            if fields.get("purpose") == "verification_code":
                fallback_phase = "ready"
                if action != "observe":
                    raise SiteConfigError("请先用 observe 核对本机验证码卡处理后的原页面。")
                receipt = fields["receipt"]
                observation = browser.browser_action(handle, "observe")
                result = record_observation(store, row, observation, resend_requested=receipt == "resend")
                if receipt == "resend" or result.get("needs_human_verification") or result.get("needs_account_input"):
                    return result
                if receipt == "filled":
                    result["reason"] = "已在原窗口填写验证码。若已自动登录请核实结果，否则勾选必需的登录协议并提交，继续原任务。"
                else:
                    result["reason"] = "验证码填写结果待核对。请先观察站点当前状态；若仍需输入，从当前真实控件重新开卡。"
                return result
            identity = _unseal(row["identity"], run + "/identity")
            method = row["selected_method"]
            if fields.get("try_session") and not row["used_identity"]:
                with store._transaction() as db:
                    saved = db.execute("""SELECT session FROM deployment_accounts WHERE account_id=? AND deployment_id=?
                                       AND revision=?""", (row["account_id"], row["deployment_id"], row["revision"])).fetchone()
                if saved and saved["session"]:
                    state = _unseal(saved["session"], row["account_id"] + "/session")
                    observation = browser.restore_session(handle, storage_state=state, expected_origin=row["login_origin"],
                                                          secrets=(identity["username"], identity.get("password")))
                    return record_observation(store, row, observation, restored=True,
                                              identity_action="已载入选定账号的会话。请核对实际页面再继续。")
            if fields.get("field_method") == method and (fields["username_ref"] or fields["password_ref"]):
                observation = browser.fill_private(handle, username_ref=fields["username_ref"], password_ref=fields["password_ref"],
                                                   username=identity["username"], password=identity.get("password"),
                                                   expected_origin=row["login_origin"], login_method=method)
                if observation.get("human_verification") and not observation.get("performed"):
                    # 卡片打开后才弹出的验证可能中断填写；保留已选身份，等原页恢复后用新引用续办。
                    return record_observation(store, row, observation)
                used = method if method == "verification_code" or fields["password_ref"] else None
                return record_observation(store, row, observation, executed_method=used,
                                          identity_action="已在本机填写指定字段，请依据当前页面继续原任务。")
            observation = browser.select_login_method(handle, method)
            result = record_observation(store, row, observation)
            if not result.get("reason"):
                result["reason"] = "已选定登录方式和身份。请按 observation.login_method 打开对应表单，再用 credentials 填写最新字段。"
            return result
        if action == "choose_login":
            return choose_login(store, row, handle, environment, method_refs=method_refs)
        if action in {"credentials", "retry_credentials"}:
            if action == "retry_credentials":
                visible_evidence(_unseal(row["observation"], run + "/page"), value)
            if not username_ref and not password_ref:
                raise SiteConfigError("请指明当前可见的账号或密码字段，选择方式时请用 choose_login。")
            return choose_login(store, row, handle, environment, username_ref=username_ref, password_ref=password_ref,
                                retry=action == "retry_credentials")
        if action == "request_code":
            if ref and code_refs:
                raise SiteConfigError("单格验证码用 ref，多格用 code_refs，请只提供一组。")
            refs = code_refs if code_refs is not None else [ref] if ref else browser.code_fields(handle)
            return request_code(store, row, handle, refs, value)
        if action == "wait_for_user":
            # 由原快照的引用或现场提示定位验证区域，先查页面再决定是否需要用户。
            observation = browser.browser_action(handle, action, ref=ref, value=value)
            render_state = observation.get("render", {}).get("state")
            if observation.get("human_verification") or observation.get("otp_input") or render_state in {"loading", "timed_out"}:
                return record_observation(store, row, observation)
            if row["account_id"] and row["used_identity"] and row["login_origin"]:
                refs = browser.code_fields(handle)
                if refs:
                    return request_code(store, row, handle, refs, observation=observation)
            result = record_observation(store, row, observation)
            result["reason"] = "当前窗口未核实仍需本人操作的验证。请根据这次观察继续原任务。"
            return result
        if action == "confirm_login":
            observation = browser.browser_action(handle, "observe")
            if observation.get("render", {}).get("state") in {"loading", "timed_out"}:
                return record_observation(store, row, observation)
            confirm_identity(store, row, handle, observation, value)
            observation.pop("performed", None)
        else:
            observation = browser.browser_action(handle, action, ref=ref, value=value, tab=tab)
        return record_observation(store, row, observation)
    finally:
        # 操作若抛错或发生环境追问，保留现场；不能自动重复一次可能已执行的点击或填写。
        with store._transaction() as db:
            db.execute("""UPDATE browser_tasks SET phase=?,actor_pid=NULL,actor_stamp=NULL
                       WHERE run_id=? AND phase='acting' AND claim_token=?""", (fallback_phase, run, row["claim_token"]))


def finish_task(store, run, outcome, evidence, method=None, auth_evidence=None, auth_unconfirmed=None):
    """用最近页面的实际证据结案，只将成功走通的只读查询按访问身份保存给新任务。"""
    statuses = {"found": "read", "empty": "read", "denied": "blocked", "invalid_credentials": "blocked", "mismatch": "blocked",
                "authenticated": "authenticated", "blocked": "blocked"}
    if outcome not in statuses:
        raise SiteConfigError("请选择实际查询或登录结果。")
    if auth_unconfirmed is not None and (not isinstance(auth_unconfirmed, str) or not auth_unconfirmed.strip()
                                         or len(auth_unconfirmed) > 400 or auth_evidence or outcome == "authenticated"):
        raise SiteConfigError("无法核实登录时请单独说明原因，最多 400 字。")
    row, handle = claim_action(store, run)
    if handle is None:
        if row["phase"] == "input":
            return waiting_input_result(row)
        return store.get(run)
    run_closed = False
    try:
        pending = handle_render_wait(store, row, handle, "finish")
        if pending is not None:
            # 等待途中出现表单或错误正文时先交还最新观察，旧标题不能立即结案。
            return pending
        if row["phase"] == "ready":
            raise SiteConfigError("卡片已提交，请先观察原运行并继续填写。")
        needs_proof = bool(not row["authenticated"] and (row["executed_method"] or row["restored"])
                           and outcome in {"found", "empty", "denied", "mismatch"})
        if needs_proof and not auth_evidence and not auth_unconfirmed:
            raise SiteConfigError("本次使用了所选身份。请用 confirm_login 核实受保护页面，或传入 auth_evidence 引用当前页面的登录证据。"
                                  "如只能核对业务结果，请在 auth_unconfirmed 说明当前为何无法确认登录。")
        live_proof = outcome == "blocked" or row["phase"] == "manual" or bool(not row["authenticated"] and (auth_evidence or outcome == "authenticated"))
        observation = (browser.browser_action(handle, "observe") if live_proof else
                       _unseal(row["observation"], run + "/page"))
        if observation.get("render", {}).get("state") in {"loading", "timed_out"}:
            return record_observation(store, row, observation)
        if outcome == "blocked":
            title = observation.get("title", "").strip()
            parts = evidence if isinstance(evidence, list) else [evidence]
            http_status = observation.get("render", {}).get("http_status")
            has_http_proof = isinstance(http_status, int) and 400 <= http_status <= 599 and title == f"HTTP {http_status}"
            try:
                if title and not has_http_proof and all(isinstance(part, str) and part.strip() == title for part in parts):
                    raise SiteConfigError("页面标题不足以判定任务受阻。")
                proof = visible_evidence(observation, evidence, include_title=False)
            except SiteConfigError as exc:
                result = record_observation(store, row, observation)
                result["reason"] = f"{exc} 请依据最新正文、控件或主文档的 HTTP 错误继续。"
                return result
        else:
            proof = visible_evidence(observation, evidence)
        # 确认仍在验证码表单的错码可在原运行更正，不以密码错误或通用阻塞关闭。
        if (outcome in {"invalid_credentials", "blocked"} and row["used_identity"] and row["login_origin"]
                and re.search(r"验证码|短信码|\b(?:code|otp)\b", proof, re.I) and code_error_kind(proof)):
            refs = browser.code_fields(handle)
            if refs:
                return request_code(store, row, handle, refs, evidence, observation=observation)
        if not row["authenticated"] and outcome == "authenticated":
            confirm_identity(store, row, handle, observation, auth_evidence or evidence)
        elif not row["authenticated"] and auth_evidence and row["used_identity"]:
            confirm_identity(store, row, handle, observation, auth_evidence)
        if auth_unconfirmed is not None:
            # 业务回执仍可交付；未核实身份的方法不能作为该账号的已验证知识再次使用。
            method = None
            auth_unconfirmed = browser.clean_method(handle, auth_unconfirmed.strip())
        elif not method and outcome in {"found", "empty"}:
            actions = json.loads(row["actions"])
            if any(item["action"] in {"fill", "select", "set_slider"} for item in actions):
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
            detail = reason + "：" + proof
            if auth_unconfirmed:
                detail += "。登录尚未核实：" + auth_unconfirmed
            end_task(store, db, run, statuses[outcome], outcome, detail)
        run_closed = True
    finally:
        if run_closed:
            browser.close_browser(handle)
        else:
            with store._transaction() as db:
                db.execute("""UPDATE browser_tasks SET phase=?,actor_pid=NULL,actor_stamp=NULL
                           WHERE run_id=? AND phase='acting' AND claim_token=?""", (row["phase"], run, row["claim_token"]))
    return store.get(run)
