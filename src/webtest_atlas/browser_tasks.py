"""把逐步浏览、私有卡和可复用查询关联到同一次 Atlas 运行。"""

import hashlib
import json
import os
import re
from datetime import datetime, timedelta
from uuid import uuid4

from . import agent_browser as browser
from . import query_knowledge as knowledge_store
from .browser import PageFailure
from .landing import _origin, canonical_entry
from .site_config import SiteConfigError, _seal, _unseal
from .store import SiteSelectionError, _owner_exited, _process_stamp, _utc_now
from .task_accounts import LOGIN_METHODS, input_receipt, identity_for_username, is_contact_label, requested_label, saved_identity, selected_account


EXPLORATION_STEP_LIMIT = 60
EXPLORATION_SECONDS = 300
DISCOVERY_STATUSES = {"verified", "observed", "denied", "pending"}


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
          AND (NOT ? OR EXISTS(SELECT 1 FROM knowledge_methods m JOIN knowledge_checks c USING(method_id)
                              WHERE m.deployment_id=d.deployment_id AND c.status='verified'))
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


def task_row(db, run):
    """读取运行所属的部署和浏览器阶段；外部仅通过脱敏后的工具结果访问它。"""
    row = db.execute("""SELECT t.*,d.environment,d.entry_url FROM browser_tasks t
                     JOIN deployments d USING(deployment_id) WHERE t.run_id=?""", (run,)).fetchone()
    if not row:
        raise SiteConfigError("找不到这次浏览器任务。")
    return row


def exploration_row(db, run):
    """取本次任务的目标、已计动作和预算，旧运行没有这一行。"""
    return db.execute("SELECT * FROM exploration_runs WHERE run_id=?", (run,)).fetchone()


def exploration_exhausted(state):
    """展示、受理本机卡和执行动作都按同一运行的真实预算判断。"""
    return bool(state and state["mode"] == "explore" and (
        state["step_count"] >= state["step_limit"] or _utc_now() >= state["deadline_at"]
    ))


def exploration_unavailable(state):
    """卡片、历史和任务控制使用同一份停止与预算判定。"""
    return bool(state and (state["stop_requested"] or exploration_exhausted(state)))


def exploration_reply(db, run, result):
    """将已落库的探索进度补给本次工具结果，普通业务调用沿用原返回字段。"""
    progress = knowledge_store.exploration_progress(db, run)
    if progress is not None:
        result["exploration"] = progress
    return result


def prior_progress(db, run, account):
    """给续办任务找回同一身份的原覆盖清单，受保护发现等重新确认身份后再返回。"""
    state = exploration_row(db, run)
    previous = state["resume_run_id"] if state else None
    if previous and task_row(db, previous)["account_id"] == account:
        return {"run_id": previous, **knowledge_store.exploration_progress(db, previous)}
    return None


def task_goal(goal):
    """只接受简短的模块或业务目标名称，清除模型传入的引用、邮箱和地址。"""
    if goal is None:
        return None
    if not isinstance(goal, str) or not 1 <= len(goal.strip()) <= 160:
        raise SiteConfigError("请用最多 160 字指出模块或业务目标，不包含具体记录编号或身份信息。")
    text = " ".join(goal.split())
    if re.search(r"https?://|[\w.+-]+@|\bs\d+:e\d+\b|(?<!\d)\d{7,}(?!\d)", text, re.I):
        raise SiteConfigError("模块或业务目标请省略网址、控件引用和具体记录编号或身份信息。")
    return text


def exploration_limits(mode, max_steps, max_seconds):
    """普通任务沿用现有运行方式；探索预算有默认值并允许调用方在范围内修改。"""
    if mode == "task" and max_steps is None and max_seconds is None:
        return None, None
    if mode != "explore":
        raise SiteConfigError("探索预算仅适用于 mode=explore 的任务。")
    steps = EXPLORATION_STEP_LIMIT if max_steps is None else max_steps
    seconds = EXPLORATION_SECONDS if max_seconds is None else max_seconds
    if type(steps) is not int or type(seconds) is not int or not 1 <= steps <= 200 or not 1 <= seconds <= 1800:
        raise SiteConfigError("探索步数需在 1–200，探索时间需在 1–1800 秒。")
    return steps, seconds


def resume_exploration(store, db, run, *, url, site_name, environment, previous_run_id, deployment_id):
    """按已绑定的探索记录找回原部署；旧窗口中断时由历史读取保留已落库的发现。"""
    if url or site_name or previous_run_id or deployment_id:
        raise SiteConfigError("续查时请只使用原探索运行编号和原环境。")
    old = task_row(db, run)
    progress = exploration_row(db, run)
    owner = db.execute("SELECT * FROM runs WHERE run_id=?", (run,)).fetchone()
    if not progress or progress["mode"] != "explore" or not old["session_id"]:
        raise SiteConfigError("找不到此对话已登记的探索运行。")
    orphans = []
    if owner["finished_at"] is None and not store._recover_interruption(db, owner, orphans=orphans):
        raise SiteConfigError("原探索仍在运行，请先查看进度或停止后再续查。")
    if environment and environment != old["environment"]:
        raise SiteConfigError("续查环境与原探索不同，请重新指定站点和环境发起探索。")
    return old, progress["goal"], next(iter(orphans), None)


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
        if render.get("signal") == "action_pending":
            if state == "timed_out":
                return f"本次操作等了 {seconds} 秒仍未完成。原窗口已保留，可继续等待或结束等待。"
            return "本次操作仍在处理。请用 observe 等待原结果，不能重复提交或引用旧内容。"
        seen = "当前仅见加载提示" if render.get("signal") == "loading_indicator" else "尚未看到可操作控件或可读正文"
        if render.get("signal") == "main_pending":
            seen = "主内容还未出现，目前只有页面框架或标题"
        if state == "timed_out":
            return f"等待页面已达 {seconds} 秒，{seen}。已保留原窗口。可回复“继续”等待，或回复“结束等待”。"
        return f"等待页面 {seconds} 秒，{seen}。请用 observe 继续在原窗口等待。"
    if seconds and state == "ready":
        return f"等待约 {seconds} 秒后已读到页面内容。"
    return None


def save_render_progress(store, db, run, observation, paused):
    """把可继续的加载状态与等待实耗一起写进运行历史，公开读取保留原有运行类型。"""
    feedback = render_feedback(observation)
    if recovery := observation.get("tab_recovery"):
        notice = {"rejected": "未切换到不可用或其他来源的标签，已保留原页面。",
                  "restored": "原标签已关闭或来源改变，已找回本次任务的业务页面。",
                  "preserved": "已保留找回的业务页面，没有重开登录入口。"}[recovery]
        feedback = notice + (feedback or "请依据这次观察继续原任务。")
    status = db.execute("""UPDATE runs SET status=CASE WHEN ? AND kind='login' THEN 'waiting' ELSE 'running' END,
        reason=? WHERE run_id=? RETURNING status""", (paused, feedback or "正在依据当前页面继续执行。", run)).fetchone()[0]
    if feedback:
        store._step(db, run, "waiting" if paused else "read", feedback, _utc_now())
    return status, feedback


def start_task(store, url=None, site_name=None, environment=None, login=False, new_account=False, account_number=None,
               *, login_method=None, previous_run_id=None, account_label=None, account_ref=None,
               deployment_id=None, all_sites=False, site_names=None, mode="task", goal=None,
               max_steps=None, max_seconds=None, resume_run_id=None):
    """为选定部署建立任务和探索预算，打开独立浏览器并按业务目标读取知识。"""
    step_limit, seconds = exploration_limits(mode, max_steps, max_seconds)
    goal = task_goal(goal)
    if resume_run_id is not None and (mode != "explore" or all_sites):
        raise SiteConfigError("只可按单次探索的运行编号续查。")
    if login_method is not None and (login_method not in LOGIN_METHODS or not login):
        raise SiteConfigError("请为明确的登录请求指定密码或验证码方式。")
    if account_label is not None and (not isinstance(account_label, str) or not 1 <= len(account_label.strip()) <= 200
                                      or new_account or account_number is not None):
        raise SiteConfigError("请只指定一个明确的账号标识或编号。")
    if account_ref is not None and (account_label is not None or account_number is not None or new_account):
        raise SiteConfigError("请只指定一个账号。")
    label = account_label.strip() if account_label else None
    if resume_run_id and (account_ref is not None or account_label is not None or account_number is not None or new_account):
        raise SiteConfigError("续查沿用原探索的身份范围，不能在启动时指定其他身份。")
    if resume_run_id and not any((url, site_name, environment, previous_run_id, deployment_id)):
        # 已到期的待办无需用户先尝试一次已失效的操作。仅收尾已绑定、没有在途动作的原探索。
        with store._transaction(mode="ro") as db:
            prior = task_row(db, resume_run_id)
            expired = (prior["session_id"] and prior["phase"] in {"input", "manual", "active", "ready"}
                       and exploration_exhausted(exploration_row(db, resume_run_id)))
        if expired:
            exploration_end(store, resume_run_id, "exploration_budget")
    old_task, orphan = None, None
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
        if resume_run_id is not None:
            old_task, old_goal, orphan = resume_exploration(
                store, db, resume_run_id, url=url, site_name=site_name, environment=environment,
                previous_run_id=previous_run_id, deployment_id=deployment_id,
            )
            # runs.kind 在结案后描述结果。用原任务已选或指定的方式续查，不由模型复述的参数增加授权。
            original_method = old_task["selected_method"] or old_task["requested_method"]
            if (login and not original_method) or (login_method and login_method != original_method):
                raise SiteConfigError("续查不能改变原登录要求。请只传 mode=explore 和原 resume_run_id。")
            login = bool(original_method and not old_task["authenticated"])
            login_method = original_method if login else None
            goal = goal or old_goal
            previous_run_id = resume_run_id
        deployment, address = locate(store, db, url, site_name, environment, login, previous_run_id=previous_run_id,
                                     deployment_id=deployment_id)
        dep = deployment["deployment_id"]
        if old_task and dep != old_task["deployment_id"]:
            raise SiteConfigError("原探索的部署已更新，请明确指定当前部署并重新探索。")
        registered = db.execute("SELECT site_name FROM site_entries WHERE deployment_id=?", (dep,)).fetchone()
        supplied = None
        if account_ref is not None:
            label, supplied = claim_identity(db, account_ref, deployment, address, login_method)
            if supplied:
                login_method = "password"
        old_account = old_task["account_id"] if old_task else None
        if old_account and not old_task["authenticated"] and not db.execute(
                "SELECT 1 FROM deployment_accounts WHERE account_id=? AND last_verified IS NOT NULL",
                (old_account,)).fetchone():
            # 尚未通过验证的输入不构成可跨运行复用的身份。
            old_account = None
        if old_account and not (label or account_number or new_account):
            account_number = db.execute("SELECT number FROM deployment_accounts WHERE account_id=?", (old_account,)).fetchone()[0]
        account = (identity_for_username(db, dep, label) if supplied else
                   selected_account(db, dep, account_number, new_account, label))
        account_id = account["account_id"] if account else None
        if old_account and account_id != old_account:
            raise SiteConfigError("原探索属于之前选择的身份。请用同一账号续查，换账号可重新发起探索。")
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
        deadline = (datetime.fromisoformat(_utc_now()) + timedelta(seconds=seconds)).isoformat(timespec="microseconds") if seconds else None
        host_pid = os.getpid() if mode == "explore" else None
        db.execute("""INSERT INTO exploration_runs(run_id,mode,goal,step_limit,deadline_at,resume_run_id,host_pid,host_stamp)
                      VALUES(?,?,?,?,?,?,?,?)""", (run, mode, goal, step_limit, deadline, resume_run_id,
                                                  host_pid, _process_stamp(host_pid) if host_pid else None))
        # 旧调用按明确点名的账号读取，目标导向任务在当前会话重新核对受保护页后才返回专属方法。
        knowledge = knowledge_store.load_methods(db, dep, account_id if mode == "task" and goal is None else None, goal)
        expectations = knowledge_store.load_expectations(db, dep, None, goal)
    handle = None
    try:
        if orphan:
            browser.close_browser(orphan)
        private_values = identity or {}
        secrets = tuple(value for value in (label, private_values.get("username"), private_values.get("password")) if value)
        handle, observation = browser.start_browser(address, storage_state=state, secrets=secrets, login_method=login_method,
                                                    **({"explore": True} if mode == "explore" else {}))
        paused = observation.get("render", {}).get("state") == "timed_out"
        with store._transaction() as db:
            db.execute("UPDATE browser_tasks SET phase=?,handle=?,observation=? WHERE run_id=?",
                       ("manual" if paused else "active", _seal(handle, run + "/browser"), _seal(observation, run + "/page"), run))
            db.execute("UPDATE runs SET owner_pid=?,owner_stamp=? WHERE run_id=?",
                       (handle["pid"], _process_stamp(handle["pid"]), run))
            store._step(db, run, "read", "已打开入口" + ("，已读取所选范围内验证过的查询方法。" if knowledge else "。"), _utc_now())
            if resume_run_id:
                store._step(db, run, "read", "已从既有探索续查，重新打开站点：" + resume_run_id, _utc_now())
            status, feedback = save_render_progress(store, db, run, observation, paused)
            progress = knowledge_store.exploration_progress(db, run)
            resumed = prior_progress(db, run, None)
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
    if progress is not None:
        result["exploration"] = progress
    if resumed:
        result["resumed_from"] = resumed
    if expectations:
        result["expectations"] = expectations
    return pending_stop(store, run) or result


def claim_action(store, run, *, resend_code=False):
    """一次只执行一个浏览器操作；中断后允许重新观察，重复提交私有输入另行确认。"""
    with store._transaction() as db:
        row = task_row(db, run)
        if row["phase"] == "acting" and _owner_exited(row["actor_pid"], row["actor_stamp"]):
            previous = _unseal(row["private_fields"], run + "/fields") if row["private_fields"] else {}
            if previous.get("purpose") == "verification_code" and previous["card_id"] == row["claim_token"]:
                input_receipt(store, db, run, previous, "reobserve")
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


def visible_evidence(observation, evidence):
    """核对可见正文。详情可跨控件，列表里的编号和状态必须有共同的记录。"""
    fragments = evidence if isinstance(evidence, list) else (evidence or "").splitlines()
    parts = [" ".join(part.split()) for part in fragments if isinstance(part, str) and part.strip()]
    if not parts or len(parts) != len(fragments) or sum(map(len, parts)) > 1500:
        raise SiteConfigError("请引用当前页面中的编号、状态或提示等可见文字。不同位置分别放进字符串数组。")
    if observation.get("action_pending") or observation.get("render", {}).get("state") in {"loading", "timed_out"}:
        raise SiteConfigError("当前操作仍在等待结果，请继续观察原页面。")
    lines, records = [], []
    row_indent = None
    for line in (observation.get("snapshot") or "").splitlines():
        # 沿可访问性树的缩进关联记录，不能把相邻行的两个字段拼成一条结果。
        stripped = line.lstrip()
        indent = len(line) - len(stripped)
        if row_indent is not None and indent <= row_indent:
            row_indent = None
        role = stripped.removeprefix("- ").partition(" ")[0].rstrip(":")
        if role in {"row", "listitem", "treeitem"}:
            row_indent = indent
            records.append([])
        # 去掉控件引用等观察工具元信息；它们不构成业务证据。
        line = re.sub(r"\s*\[(?:ref=|level=|cursor=)[^\]]+\]", "", line)
        line = re.sub(r'^\s*- [\w-]+(?:\s+|:\s*|$)', "", line)
        content = line.strip().strip('"').strip()
        if content:
            lines.append(" ".join(content.split()))
            if row_indent is not None:
                records[-1].append(lines[-1])
    render = observation.get("render", {})
    status = render.get("http_status")
    if render.get("signal") == "http_error" and isinstance(status, int) and 400 <= status <= 599:
        lines.append(f"HTTP {status}")
    joined = " ".join(lines)
    if not all(part in joined for part in parts):
        examples = " / ".join(lines[-3:])[:200]
        raise SiteConfigError("有片段与当前页面不符。不同节点分别引用，例如：" + examples)
    if len(records) > 1:
        texts = [" ".join(record) for record in records]
        fields = [part for part in parts if any(part in text for text in texts)]
        if fields and not any(all(part in text for part in fields) for text in texts):
            raise SiteConfigError("编号与状态不在同一条记录中，请进入目标详情或引用同一行。")
        for part in parts:
            if any(part in text for text in texts):
                continue
            if any(part in " ".join(pair) and part not in pair[0] and part not in pair[1]
                   for pair in zip(texts, texts[1:])):
                raise SiteConfigError("证据跨越了不同记录，请核对目标所在行。")
    return " · ".join(parts)


def live_observation(row, handle):
    """在原标签重读相同快照分段。若任务上下文已经改变，先把新现场交还给调用者。"""
    previous = _unseal(row["observation"], row["run_id"] + "/page") if row["observation"] else {}
    offset = previous.get("offset")
    current = browser.browser_action(handle, "observe", **({"value": str(offset)} if offset else {}))
    changed = any(previous.get(key) is not None and previous.get(key) != current.get(key)
                  for key in ("tab", "navigation_key"))
    waiting = current.get("render", {}).get("state") in {"loading", "timed_out"}
    return current, bool(changed or waiting or current.get("action_pending") or current.get("tab_recovery"))


def result_actions(actions):
    """仅保留能实际打开业务结果的步骤。重开受保护详情也是一次真实导航。"""
    return [item for item in actions if item.get("action") in {"click", "press", "select", "set_slider", "reopen_entry"}]


def choose_login(store, row, handle, environment, *, username_ref=None, password_ref=None, retry=False, method_refs=None, correct_account=False):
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
        # 只有尚未取得私有结果的当前登录才可更正账号。已绑定的历史身份和授权不能借重试转移。
        progress = exploration_row(db, run)
        editable = bool(retry and username_ref and account and not account["last_verified"] and not row["authenticated"]
                        and not row["restored"] and not account["session"] and not account["credentials"]
                        and (correct_account or row["requested_label"]) and not row["account_number"]
                        and not (progress and (progress["resume_run_id"] or progress["reused_method_id"])))
        if correct_account and not editable:
            raise SiteConfigError("该身份已绑定已有任务，不能直接更换。请使用新任务选择其他身份。")
        card_fields = {**fields, "retry": retry, "methods": methods, "fixed_method": fixed_method, "card_id": str(uuid4()), "identifier_step": identifier_step,
                       "edit_identifier": editable, "identifier_error": correct_account,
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
    if (observation.get("login_form_active") or observation.get("credential_form_visible")
            or observation.get("human_verification") or observation.get("otp_input")):
        raise SiteConfigError("本次填写的表单或验证仍在显示。请在原运行核对登录后的受保护页面，再确认身份。")
    proof = visible_evidence(observation, evidence)
    if observation.get("render", {}).get("signal") == "http_error" or proof == observation.get("title", "").strip():
        raise SiteConfigError("页面标题无法证明登录成功，请引用受保护内容中的实际字段或身份信息。")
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
        if not row["authenticated"]:
            # 第一次核对身份之后才开始收集业务操作步骤，避免把登录按钮写进查询方法。
            db.execute("UPDATE exploration_runs SET action_start=? WHERE run_id=?", (len(json.loads(row["actions"])), run))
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


def open_input_card(store, db, run, fields):
    """浏览器暂停后，私有卡、运行状态及本次等待原因在同一事务中生效。"""
    receiver = fields["purpose"] == "receiver"
    reason = ("检测到新接收方，请在当前对话的本机卡确认，原请求尚未发送。" if receiver else
              "请在当前对话的本机卡填写验证码，Atlas 将继续处理登录。")
    db.execute("""UPDATE browser_tasks SET phase='input',private_fields=?,actor_pid=NULL,actor_stamp=NULL
               WHERE run_id=?""", (_seal(fields, run + "/fields"), run))
    db.execute("UPDATE runs SET kind='login',status='waiting',reason=? WHERE run_id=?", (reason, run))
    store._step(db, run, "waiting", reason, _utc_now())
    flag = "needs_receiver_confirmation" if receiver else "needs_verification_code"
    return {"run_id": run, "status": "waiting", "needs_account_input": True, flag: True, "reason": reason}


def waiting_input_result(row):
    """重复观察或尝试结案时交回已打开的同一张卡，保留宿主等待验证码的状态。"""
    fields = _unseal(row["private_fields"], row["run_id"] + "/fields")
    result = {"run_id": row["run_id"], "status": "waiting", "needs_account_input": True,
              "reason": "请在当前对话的本机卡补齐所需输入。"}
    if fields.get("purpose") == "receiver":
        result.update(needs_receiver_confirmation=True, reason="请在本机卡确认接收方，不要重复提交。")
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
        return open_input_card(store, db, run, fields)


def login_transport_feedback(transport):
    """解释点击之后真正看到的网络事实，不能据候选请求、占位符或原表单断定密码错误。"""
    state = transport["state"]
    if state == "response":
        return f"提交期间观察到同一页面的 POST 返回 HTTP {transport['http_status']}，仍需核对页面结果。"
    if state == "multiple":
        blocked = "其中有请求被 Atlas 拦截。" if transport["blocked"] else ""
        return "提交期间有多个候选请求，无法确认哪条用于登录。" + blocked
    return {
        "blocked_origin": "Atlas 拦截了未登记的认证接收方，该 POST 未送达。请在本机核对本部署的来源和用途。",
        "blocked_redirect": "接收方要求通过重定向重发 POST。首跳可能已生效，Atlas 未转发，请先核对页面。",
        "blocked_write": "Atlas 拦截了目标可能改变业务数据的 POST，该请求未送达。",
        "blocked_private_url": "Atlas 阻止把私密信息写入网址，已停止该导航。",
        "failed": "提交期间的 POST 出现网络错误，未收到 HTTP 响应。",
        "pending": "等待结束时同页 POST 尚未返回，请在原运行观察页面，不要重复提交。",
        "not_observed": "本次等待期间未观察到同页 POST，无法确认登录请求是否送达。",
    }[state]


def record_observation(store, row, observation, *, identity_action=None, executed_method=None, restored=False,
                       resend_requested=False):
    """替换本次可验证观察，长期动作只记录控件语义，避免保存输入值与临时引用。"""
    run = row["run_id"]
    if fields := observation.get("receiver_request"):
        if not row["session_id"] or row["login_origin"] != fields["source"]:
            raise SiteConfigError("缺少原对话或登录来源已改变，原请求未发送。")
        with store._transaction() as db:
            return open_input_card(store, db, run, fields)
    performed = observation.get("performed") or {}
    transport = observation.get("login_transport") or observation.get("code_transport")
    submission = login_transport_feedback(transport) if transport else None
    if submission and observation.get("blocked_receiver"):
        purpose = "发码" if observation.get("code_transport") else "登录"
        submission += f" {purpose}接收方 {observation['blocked_receiver']}"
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
        if performed and performed.get("action") in {"hover", "click", "fill", "press", "select", "select_tab", "back", "scroll",
                                                     "submit_login", "send_code", "resend_code", "set_slider", "reopen_entry"}:
            semantic = {key: str(performed.get(key, ""))[:180] for key in ("action", "role", "name")}
            detail = " · ".join(v for v in semantic.values() if v)
            network = observation.get("action_network", {})
            if submission:
                # 不将认证接口路径写入长期步骤或视为业务查询证据。
                detail += " · " + submission
                network = {}
            elif network.get("request_state") == "verified":
                request = network["requests"][0]
                detail += f" · 请求 {request['method']} {request['path_template']} · HTTP {request['status']}"
            elif network.get("request_state") == "pending":
                detail += " · 请求对应关系待核实"
            store._step(db, run, "read", detail, _utc_now())
            actions.append({**semantic, **network})
        db.execute("""UPDATE browser_tasks SET phase=?,observation=?,actions=?,actor_pid=NULL,
                   used_identity=CASE WHEN ? THEN 1 ELSE used_identity END,
                   actor_stamp=NULL,private_fields=?,executed_method=COALESCE(?,executed_method),
                   restored=CASE WHEN ? THEN ? ELSE restored END WHERE run_id=?""",
                   ("manual" if paused else "active", _seal(observation, run + "/page"), json.dumps(actions, ensure_ascii=False), bool(identity_action),
                    row["private_fields"] if deferred else None, executed_method, bool(identity_action), restored, run))
        if fields:
            return open_input_card(store, db, run, fields)
        status, feedback = save_render_progress(store, db, run, observation, paused)
        if otp.get("state") == "send_error":
            feedback = "页面提示“" + otp.get("reason", "获取验证码失败") + "”。请依据当前表单提示继续。"
            db.execute("UPDATE runs SET reason=? WHERE run_id=?", (feedback, run))
            store._step(db, run, "read", feedback, _utc_now())
        task = exploration_row(db, run)
        goal = task["goal"] if task else None
        legacy = not task or task["mode"] == "task" and goal is None
        account = row["account_id"] if row["authenticated"] or legacy else None
        knowledge = knowledge_store.load_methods(db, row["deployment_id"], account, goal) if identity_action else None
    result = {"run_id": run, "status": status, "observation": observation}
    if observation.get("human_verification"):
        result["needs_human_verification"] = True
    if paused:
        result["waiting_for_render"] = True
    if identity_action:
        result.update(knowledge=knowledge, reason=identity_action)
    if feedback:
        result["reason"] = feedback if not identity_action else identity_action + feedback
    if submission and observation.get("login_form_active") and not result.get("reason"):
        result["reason"] = submission + " 仍在原表单，不能据此认定账号或密码错误。"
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


def exploration_end(store, run, outcome):
    """结束探索并关闭窗口。停止遇到已在执行的动作时只登记停止请求，由该动作收尾。"""
    reasons = {"explored": "已结束探索，发现和证据可按原运行编号查看。",
               "exploration_budget": "探索已达到步数或时间预算，已有发现和证据已保留。",
               "exploration_stopped": "已停止探索，已有发现和证据已保留。"}
    handle = None
    with store._transaction() as db:
        row = task_row(db, run)
        state = exploration_row(db, run)
        if not state or state["mode"] != "explore":
            raise SiteConfigError("这次运行没有启用探索。")
        if row["phase"] in {"acting", "opening"}:
            if outcome == "exploration_stopped":
                reason = "已请求停止探索，正在等当前一步结束。"
                db.execute("UPDATE exploration_runs SET stop_requested=1,stop_reason=? WHERE run_id=?", (reason, run))
                return exploration_reply(db, run, {"run_id": run, "status": "running", "reason": reason})
            raise SiteConfigError("当前一步仍在执行，请等结束后再结案。")
        if row["phase"] != "done":
            handle = _unseal(row["handle"], run + "/browser") if row["handle"] else None
            if state["stop_requested"]:
                outcome = "exploration_stopped"
            elif outcome == "explored" and exploration_exhausted(state):
                outcome = "exploration_budget"
            if outcome != "explored":
                db.execute("UPDATE exploration_runs SET stop_reason=? WHERE run_id=?", (reasons[outcome], run))
            end_task(store, db, run, "read", outcome, reasons[outcome])
    if handle:
        browser.close_browser(handle)
    return store.get(run)


def pending_stop(store, run):
    """动作结束后执行在途停止。最后一步的结果仍能保存，但不能发出无法使用的卡。"""
    with store._transaction(mode="ro") as db:
        state = exploration_row(db, run)
        if not exploration_unavailable(state):
            return None
        phase = task_row(db, run)["phase"]
        if phase in {"acting", "opening", "done"}:
            return None
        if state["stop_requested"]:
            reason = "exploration_stopped"
        elif phase in {"input", "manual", "ready"} or _utc_now() >= state["deadline_at"]:
            reason = "exploration_budget"
        else:
            return None
    return exploration_end(store, run, reason)


def count_exploration_action(store, row, action, ref, tab):
    """在浏览器动作前扣减预算，重复导航按页面和控件语义限制；调取进度不会耗用预算。"""
    run = row["run_id"]
    with store._transaction() as db:
        state = exploration_row(db, run)
        if not state or state["mode"] != "explore":
            return None
        if state["stop_requested"]:
            return "exploration_stopped"
        if exploration_exhausted(state):
            return "exploration_budget"
        observation = _unseal(row["observation"], run + "/page") if row["observation"] else {}
        visits = json.loads(state["visits"])
        # 只限制打开同一个页面或固定导航控件，不限制带新条件再次执行已证实的查询按钮。
        label = next((line.split("[ref=", 1)[0].strip() for line in observation.get("snapshot", "").splitlines()
                      if ref and "[ref=" + ref + "]" in line), "")
        if (action in {"back", "reopen_entry", "select_tab"} or action == "click"
                and label.startswith(("- link ", "- tab ", "- menuitem "))):
            origin = str(observation.get("navigation_key") or observation.get("title", ""))
            key = hashlib.sha256(json.dumps((origin, action, label, tab)).encode()).hexdigest()
            if visits.get(key, 0) >= 2:
                raise SiteConfigError("这个导航已重复走过两次，请换未覆盖的入口，或结束并查看现有进度。")
            visits[key] = visits.get(key, 0) + 1
        db.execute("UPDATE exploration_runs SET step_count=step_count+1,visits=? WHERE run_id=?",
                   (json.dumps(visits), run))
        return None


def knowledge_proof(store, row, handle, discovery, requested_method_id):
    """在同一次运行中核对当前页面证据，一并保存方法和可回查的步骤。"""
    if not isinstance(discovery, dict) or set(discovery) - {"module", "operation", "status", "parameters", "method", "evidence"}:
        raise SiteConfigError("记录发现时请给出模块、操作、状态及当前页面的证据。")
    module, operation = task_goal(discovery.get("module")), task_goal(discovery.get("operation"))
    status = discovery.get("status")
    parameters = discovery.get("parameters", [])
    method = discovery.get("method") or ""
    if (not module or not operation or not isinstance(status, str) or status not in DISCOVERY_STATUSES
            or not isinstance(method, str) or len(method.strip()) > 800
            or not isinstance(parameters, list) or len(parameters) > 12 or any(not task_goal(item) for item in parameters)):
        raise SiteConfigError("请提供简明的模块、操作名称、参数名称及有效的发现状态。")
    if status == "verified" and not method.strip():
        raise SiteConfigError("验证完成后请说明可复用的入口、操作和结果读法。")
    if row["phase"] != "active" or not row["observation"]:
        raise SiteConfigError("页面仍在等待，请核对结果后再记录发现。")
    run = row["run_id"]
    observation, changed = live_observation(row, handle)
    if changed:
        return record_observation(store, row, observation)
    render = observation.get("render", {})
    if observation.get("human_verification") or observation.get("otp_input"):
        raise SiteConfigError("页面仍在等待，请核对结果后再记录发现。")
    if row["account_id"] and not row["authenticated"]:
        raise SiteConfigError("请从当前页面核对本次所选身份后再保存发现。")
    if status == "verified" and render.get("signal") == "http_error":
        raise SiteConfigError("请先核对本次所用身份并读到业务结果，再记录已验证方法。")
    if status == "verified" and (observation.get("private_fields_visible") or observation.get("login_form_active")):
        raise SiteConfigError("当前页面仍是登录表单，无法记录为已验证业务方法。")
    proof = visible_evidence(observation, discovery.get("evidence"))
    evidence = browser.clean_method(handle, proof)
    module, operation, method = (browser.clean_method(handle, tag) for tag in (module, operation, method.strip()))
    parameters = [browser.clean_method(handle, task_goal(parameter)) for parameter in parameters]
    with store._transaction() as db:
        state = exploration_row(db, run)
        source = state["action_start"] if state else 0
        actions = json.loads(row["actions"])
        segment = actions[source:]
        executed = result_actions(segment)
        if status == "verified" and not executed:
            raise SiteConfigError("尚未实际执行本次只读操作。登录后直接展示的内容用 observed 记录，不要点击静态文字凑步骤。")
        # 未指名时按本次模块和操作的唯一键归组，不能让上一个目标接管后续发现。
        selected_id = requested_method_id
        if selected_id and (not state or state["reused_method_id"] != selected_id):
            raise SiteConfigError("请先在本次运行选择该方法，再补充新的验证证据。")
        if selected_id and status != "verified":
            raise SiteConfigError("只有重新走通原方法后才更新其验证记录。")
        current_account = row["account_id"] if row["authenticated"] else None
        if (selected_id and current_account and not db.execute(
                "SELECT 1 FROM knowledge_methods WHERE method_id=? AND account_id=?", (selected_id, current_account),
        ).fetchone()):
            # 受保护窗口核验只能新增当前身份的记录，保留原公开方法的访问证据。
            selected_id = None
        request = executed[-1] if status == "verified" else {}
        db.execute("UPDATE browser_tasks SET observation=? WHERE run_id=?", (_seal(observation, run + "/page"), run))
        now = _utc_now()
        step = store._step(db, run, "read", f"{module} · {operation} · {status}：{evidence}", now)
        saved = knowledge_store.record_discovery(
            db, run_id=run, deployment_id=row["deployment_id"], account_id=current_account, module=module, operation=operation,
            status=status, parameters=parameters, method=method,
            actions=[{key: item[key] for key in ("action", "role", "name")} for item in segment],
            proof=evidence, source_step=step, recorded_at=now, method_id=selected_id,
            requests=request.get("requests", ()), request_state=request.get("request_state", "not_observed"),
        )
        if status == "verified":
            db.execute("UPDATE exploration_runs SET action_start=? WHERE run_id=?", (len(actions), run))
        return exploration_reply(db, run, {"run_id": run, "status": "running", "discovery_id": saved, "source_step": step,
                                          "discovery_status": status, "observation": observation})


def reuse_method(store, row, method_id):
    """在执行前登记所选的已验证方法，权限按当前页面已核实的身份计算。"""
    run = row["run_id"]
    if row["phase"] != "active" or not row["observation"]:
        raise SiteConfigError("请先取得当前站点的可用页面，再选用历史方法。")
    with store._transaction() as db:
        state = exploration_row(db, run)
        account = row["account_id"] if row["authenticated"] else None
        method = knowledge_store.get_method(db, row["deployment_id"], account, method_id)
        if not state or not method:
            raise SiteConfigError("当前部署和已核实身份找不到这个已验证方法。请从本次可见的方法中选择。")
        if state["reused_method_id"] != method_id:
            db.execute("UPDATE exploration_runs SET reused_method_id=?,action_start=? WHERE run_id=?",
                       (method_id, len(json.loads(row["actions"])), run))
            store._step(db, run, "read", f"选用方法 {method_id}，来源运行 {method['source_run']} 步骤 {method['source_step']}。", _utc_now())
        return exploration_reply(db, run, {"run_id": run, "status": "running", "selected_method": method,
                                          "observation": _unseal(row["observation"], run + "/page")})


def step_task(store, run, action, ref=None, value=None, tab=None, username_ref=None, password_ref=None, environment=None,
              *, method_refs=None, code_refs=None, discovery=None, method_id=None):
    """在当前运行串行办理探索控制或浏览器动作，并公开已写入的进度。"""
    if action not in {"stop_exploration", "finish_exploration"} and (stopped := pending_stop(store, run)):
        return stopped
    if action == "finish_exploration":
        # 模型可能在看到标题时就试图结案。与普通任务一样先解决未完成的加载，真人停止始终有效。
        with store._transaction(mode="ro") as db:
            row = task_row(db, run)
            state = exploration_row(db, run)
            pending = (row and row["phase"] in {"active", "manual"} and row["observation"] and state
                       and state["mode"] == "explore" and not state["stop_requested"] and not exploration_exhausted(state)
                       and _unseal(row["observation"], run + "/page").get("render", {}).get("state") in {"loading", "timed_out"})
        if pending:
            return step_task(store, run, "observe")
        return exploration_end(store, run, "explored")
    if action == "stop_exploration":
        return exploration_end(store, run, "exploration_stopped")
    try:
        result = _step_task(store, run, action, ref, value, tab, username_ref, password_ref, environment,
                            method_refs=method_refs, code_refs=code_refs, discovery=discovery, method_id=method_id)
    except (browser.BrowserTaskError, SiteConfigError):
        if stopped := pending_stop(store, run):
            return stopped
        raise
    if "exploration_end" in result:
        return exploration_end(store, run, result["exploration_end"])
    stopped = pending_stop(store, run)
    if stopped:
        return stopped
    with store._transaction(mode="ro") as db:
        return exploration_reply(db, run, result)


def _step_task(store, run, action, ref, value, tab, username_ref, password_ref, environment, *,
               method_refs, code_refs, discovery, method_id):
    """领取一次动作权限并据真实页面执行，最后按是否完成动作恢复原阶段。"""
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
        if action == "checkpoint":
            return knowledge_proof(store, row, handle, discovery, method_id)
        if action == "use_method":
            return reuse_method(store, row, method_id)
        ending = count_exploration_action(store, row, action, ref, tab)
        if ending:
            return {"exploration_end": ending}
        if row["phase"] == "ready":
            fields = _unseal(row["private_fields"], run + "/fields")
            if fields.get("purpose") == "receiver":
                fallback_phase = "ready"
                if action != "observe":
                    raise SiteConfigError("请先用 observe 核对本机确认卡的结果。")
                decision = fields.pop("receipt")
                # 只通过私有通道消费这次回执。中途断线时回到观察，不再重送。
                fallback_phase = "active"
                observation = browser.call_worker(handle, "resume_receiver", fields=fields, decision=decision)
                return record_observation(store, row, observation)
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
                                                   expected_origin=row["login_origin"], login_method=method,
                                                   retry=fields.get("retry", False),
                                                   receiver_scope=(str(store.db_path.with_suffix(".auth.json").resolve()),
                                                                   row["deployment_id"]), receiver_cards=bool(row["session_id"]))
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
        if action in {"credentials", "retry_credentials", "correct_account"}:
            if action != "credentials":
                visible_evidence(_unseal(row["observation"], run + "/page"), value)
                if action == "correct_account" and not username_ref:
                    raise SiteConfigError("请用当前页面的账号框引用更正账号。")
            if not username_ref and not password_ref:
                raise SiteConfigError("请指明当前可见的账号或密码字段，选择方式时请用 choose_login。")
            return choose_login(store, row, handle, environment, username_ref=username_ref, password_ref=password_ref,
                                retry=action != "credentials", correct_account=action == "correct_account")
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
            observation, changed = live_observation(row, handle)
            if changed:
                return record_observation(store, row, observation)
            confirm_identity(store, row, handle, observation, value)
            observation.pop("performed", None)
            with store._transaction(mode="ro") as db:
                state = exploration_row(db, run)
                goal = state["goal"] if state else None
                knowledge = knowledge_store.load_methods(db, row["deployment_id"], row["account_id"], goal)
                expectations = knowledge_store.load_expectations(db, row["deployment_id"], row["account_id"], goal)
                resumed = prior_progress(db, run, row["account_id"])
            result = {**record_observation(store, row, observation), "knowledge": knowledge}
            if expectations:
                result["expectations"] = expectations
            if resumed:
                result["resumed_from"] = resumed
            return result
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
    if stopped := pending_stop(store, run):
        return stopped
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
        observation, changed = live_observation(row, handle)
        if changed:
            return record_observation(store, row, observation)
        if outcome == "blocked":
            title = observation.get("title", "").strip()
            parts = evidence if isinstance(evidence, list) else [evidence]
            http_status = observation.get("render", {}).get("http_status")
            has_http_proof = isinstance(http_status, int) and 400 <= http_status <= 599 and title == f"HTTP {http_status}"
            try:
                if title and not has_http_proof and all(isinstance(part, str) and part.strip() == title for part in parts):
                    raise SiteConfigError("页面标题不足以判定任务受阻。")
                proof = visible_evidence(observation, evidence)
            except SiteConfigError as exc:
                result = record_observation(store, row, observation)
                result["reason"] = f"{exc} 请依据最新正文、控件或主文档的 HTTP 错误继续。"
                return result
        else:
            if outcome in {"found", "empty", "mismatch"} and observation.get("render", {}).get("signal") == "http_error":
                raise SiteConfigError("当前只有主文档错误，不能作为查询结果。")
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
            detail = reason + "：" + proof
            if auth_unconfirmed:
                detail += "。登录尚未核实：" + auth_unconfirmed
            end_task(store, db, run, statuses[outcome], outcome, detail)
            task = exploration_row(db, run)
            current = task_row(db, run)
            typed = db.execute("SELECT 1 FROM knowledge_checks WHERE source_run=? AND status='verified'", (run,)).fetchone()
            segment = json.loads(row["actions"])[task["action_start"] if task else 0:]
            if (method and outcome in {"found", "empty"} and not typed and result_actions(segment)
                    and not observation.get("credential_form_visible") and not observation.get("login_form_active")
                    and not observation.get("human_verification") and not observation.get("otp_input")
                    and (current["authenticated"] or not current["account_id"])):
                step = db.execute("SELECT MAX(seq) FROM steps WHERE run_id=?", (run,)).fetchone()[0]
                goal = task["goal"] if task else None
                knowledge_store.record_discovery(
                    db, run_id=run, deployment_id=row["deployment_id"], account_id=current["account_id"], module="",
                    operation=goal or method, status="verified", parameters=[], method=method, actions=segment,
                    proof=proof, source_step=step, recorded_at=_utc_now(),
                )
        run_closed = True
    finally:
        if run_closed:
            browser.close_browser(handle)
        else:
            with store._transaction() as db:
                db.execute("""UPDATE browser_tasks SET phase=?,actor_pid=NULL,actor_stamp=NULL
                           WHERE run_id=? AND phase='acting' AND claim_token=?""", (row["phase"], run, row["claim_token"]))
    return store.get(run)
