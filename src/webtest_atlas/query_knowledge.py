"""按部署和所选账号保存浏览器发现、验证来源和用户提供的业务预期。"""

import json
import re
import unicodedata
from uuid import uuid4

from .site_config import SiteConfigError


_METHOD_LIMIT = 10
_EXPORT_LIMIT = 40
_DISCOVERY_STATUSES = {"verified", "observed", "denied", "pending"}
_REQUEST_STATES = {"verified", "pending", "not_observed"}
_URL = re.compile(r"https?://[^\s<>\"'\]，。；！）]+", re.I)
_QUERY = re.compile(r"\?[A-Za-z0-9_%.-]+=[^\s<>\"'\]，。；！）]+")
_EMAIL = re.compile(r"[\w.+%-]+@[\w.-]+\.[a-z]{2,}", re.I)
_PHONE = re.compile(r"(?<!\d)(?:(?:\+?86[ -]?)?1[3-9]\d{9}|\+\d{1,3}(?:[ -]?\d){8,13})(?!\d)")
_TOKEN = re.compile(r"(?i)\b(?:bearer\s+[A-Za-z0-9_.-]+|eyJ[\w-]+\.eyJ[\w-]+\.[\w-]+|(?:sk|ghp)[-_][A-Za-z0-9_-]{12,})")
_CREDENTIAL = re.compile(r"(?i)(?:\b(?:passw(?:or)?d|pwd|token|api[_ -]?key|authorization|cookie)\b|密码|口令|令牌|验证码)"
                         r"\s*[:：=]\s*[\"']?[A-Za-z0-9!@#$%^&*+./_-]{3,}")


def create_tables(db):
    """为独立业务方法、浏览证据、探索进度和业务预期追加持久化表。"""
    db.execute("""CREATE TABLE IF NOT EXISTS knowledge_methods (
        method_id TEXT PRIMARY KEY NOT NULL,
        deployment_id TEXT NOT NULL REFERENCES deployments(deployment_id), account_id TEXT,
        module TEXT NOT NULL, operation TEXT NOT NULL, module_key TEXT NOT NULL, operation_key TEXT NOT NULL,
        FOREIGN KEY(deployment_id,account_id) REFERENCES deployment_accounts(deployment_id,account_id))""")
    db.execute("""CREATE UNIQUE INDEX IF NOT EXISTS knowledge_method_scope ON knowledge_methods(
        deployment_id,COALESCE(account_id,''),module_key,operation_key)""")
    db.execute("""CREATE TABLE IF NOT EXISTS knowledge_checks (
        check_id INTEGER PRIMARY KEY, method_id TEXT NOT NULL REFERENCES knowledge_methods(method_id),
        source_run TEXT NOT NULL, source_step INTEGER NOT NULL,
        status TEXT NOT NULL CHECK(status IN ('verified','observed','denied','pending')),
        parameters TEXT NOT NULL, method TEXT NOT NULL, actions TEXT NOT NULL, requests TEXT NOT NULL,
        request_state TEXT NOT NULL CHECK(request_state IN ('verified','pending','not_observed')),
        recorded_at TEXT NOT NULL,
        UNIQUE(method_id,source_run,source_step),
        FOREIGN KEY(source_run,source_step) REFERENCES steps(run_id,seq))""")
    db.execute("""CREATE INDEX IF NOT EXISTS knowledge_checks_method ON knowledge_checks(method_id,status,recorded_at)""")
    db.execute("""CREATE INDEX IF NOT EXISTS knowledge_checks_source ON knowledge_checks(source_run,source_step)""")
    db.execute("""CREATE TABLE IF NOT EXISTS exploration_runs (
        run_id TEXT PRIMARY KEY NOT NULL REFERENCES browser_tasks(run_id),
        mode TEXT NOT NULL DEFAULT 'task' CHECK(mode IN ('task','explore')), goal TEXT,
        step_limit INTEGER CHECK(step_limit > 0), deadline_at TEXT,
        step_count INTEGER NOT NULL DEFAULT 0 CHECK(step_count >= 0),
        action_start INTEGER NOT NULL DEFAULT 0 CHECK(action_start >= 0),
        stop_requested INTEGER NOT NULL DEFAULT 0 CHECK(stop_requested IN (0,1)), stop_reason TEXT,
        reused_method_id TEXT REFERENCES knowledge_methods(method_id), resume_run_id TEXT REFERENCES browser_tasks(run_id),
        visits TEXT NOT NULL DEFAULT '{}', host_pid INTEGER CHECK(host_pid > 0), host_stamp TEXT)""")
    db.execute("""CREATE TABLE IF NOT EXISTS knowledge_expectations (
        revision INTEGER PRIMARY KEY, deployment_id TEXT NOT NULL REFERENCES deployments(deployment_id),
        account_id TEXT, module TEXT NOT NULL, operation TEXT NOT NULL, module_key TEXT NOT NULL, operation_key TEXT NOT NULL,
        expectation TEXT NOT NULL, source_run TEXT NOT NULL, source_step INTEGER NOT NULL, recorded_at TEXT NOT NULL,
        UNIQUE(source_run,source_step), FOREIGN KEY(source_run,source_step) REFERENCES steps(run_id,seq),
        FOREIGN KEY(deployment_id,account_id) REFERENCES deployment_accounts(deployment_id,account_id))""")
    db.execute("""CREATE INDEX IF NOT EXISTS knowledge_expectations_scope ON knowledge_expectations(
        deployment_id,account_id,module_key,operation_key,revision)""")


def _key(text):
    """把标签统一为可比较的字母和数字，兼容全角、空格和中英文大小写。"""
    return "".join(char for char in unicodedata.normalize("NFKC", text).casefold() if char.isalnum())


def _shared_text(text):
    """去除长久知识里可辨认的凭据、网络参数和联系方式，保留业务规则的数值。"""
    text = _QUERY.sub("〔参数〕", _URL.sub("〔地址〕", text))
    text = _CREDENTIAL.sub("〔私密〕", _TOKEN.sub("〔私密〕", text))
    return _PHONE.sub("〔电话〕", _EMAIL.sub("〔邮箱〕", text))


def _public_actions(actions):
    """仅保留脱敏后的控件语义，不接收一次性引用、详情值或其他浏览器元数据。"""
    return [{key: _shared_text(action[key]) for key in ("action", "role", "name") if key in action} for action in actions]


def _method_id(db, deployment_id, account_id, module, operation):
    """只在该部署和同一身份范围查找业务方法，公开方法的空账号也参与唯一匹配。"""
    keys = (_key(module), _key(operation))
    row = db.execute("""SELECT method_id FROM knowledge_methods WHERE deployment_id=? AND COALESCE(account_id,'')=?
        AND module_key=? AND operation_key=?""", (deployment_id, account_id or "", *keys)).fetchone()
    if row:
        return row[0]
    method_id = str(uuid4())
    db.execute("INSERT INTO knowledge_methods VALUES(?,?,?,?,?,?,?)",
               (method_id, deployment_id, account_id, module, operation, *keys))
    return method_id


def migrate_legacy_methods(db):
    """沿用旧方法的部署、账号和时间，用原运行结案步骤补齐来源编号。"""
    old_methods = db.execute("""SELECT m.*, (SELECT MAX(seq) FROM steps WHERE run_id=m.source_run) AS source_step
        FROM query_methods m ORDER BY m.verified_at,m.source_run""").fetchall()
    for row in old_methods:
        if row["source_step"] is None:
            continue
        method = _shared_text(row["method"])
        actions = json.dumps(_public_actions(json.loads(row["actions"])), ensure_ascii=False)
        method_id = _method_id(db, row["deployment_id"], row["account_id"], "", method)
        db.execute("""INSERT OR IGNORE INTO knowledge_checks
            (method_id,source_run,source_step,status,parameters,method,actions,requests,request_state,recorded_at)
            VALUES(?,?,?,'verified','[]',?,?,'[]','not_observed',?)""",
            (method_id, row["source_run"], row["source_step"], method, actions, row["verified_at"]))


def _verify_scope(db, run_id, deployment_id, account_id):
    """要求来源运行属于当前部署和对应身份，避免错误编排把知识写到其他目标。"""
    found = db.execute("""SELECT 1 FROM browser_tasks WHERE run_id=? AND deployment_id=? AND account_id IS ?
        AND (account_id IS NULL OR authenticated=1)""",
                       (run_id, deployment_id, account_id)).fetchone()
    if not found:
        raise SiteConfigError("发现或预期的来源与当前任务的站点和账号不一致。")


def _public_requests(requests):
    """仅保存合法方法、已脱敏的同源路径模板和状态，不保存其余网络数据。"""
    summaries = []
    for request in requests:
        method, path, status = (request.get(key) for key in ("method", "path_template", "status"))
        if (not isinstance(method, str) or not re.fullmatch(r"[A-Z]{1,12}", method)
                or not isinstance(path, str) or not re.fullmatch(r"/(?!/)[A-Za-z0-9/{}_:.-]{0,199}", path)
                or type(status) is not int or not 100 <= status <= 599):
            continue
        summaries.append({"method": method, "path_template": path, "status": status})
    return summaries[:8]


def record_discovery(db, *, run_id, deployment_id, account_id, module, operation, status, parameters, method,
                     actions, proof, source_step, recorded_at, method_id=None, requests=(), request_state="not_observed"):
    """在来源步骤的同一事务登记一次发现，结果原文只由该步骤保存。"""
    _verify_scope(db, run_id, deployment_id, account_id)
    module, operation, method = (_shared_text(value) for value in (module, operation, method))
    if status not in _DISCOVERY_STATUSES or not _key(operation) or not proof.strip():
        raise SiteConfigError("请给出可识别的业务操作、发现状态和对应页面证据。")
    if status == "verified" and not method.strip():
        raise SiteConfigError("已走通的操作需要说明入口、操作和结果读法。")
    if request_state not in _REQUEST_STATES:
        raise SiteConfigError("无法识别当前业务请求的关联状态。")
    if method_id is not None:
        scope = db.execute("""SELECT module_key,operation_key FROM knowledge_methods
                           WHERE method_id=? AND deployment_id=? AND account_id IS ?""",
                           (method_id, deployment_id, account_id)).fetchone()
        if not scope:
            raise SiteConfigError("原方法属于其他站点或身份。")
        if tuple(scope) != (_key(module), _key(operation)):
            raise SiteConfigError("当前业务与所选方法不同，请去掉 method_id，按新模块和操作单独记录。")
    else:
        method_id = _method_id(db, deployment_id, account_id, module, operation)
    public_requests = _public_requests(requests) if request_state == "verified" else []
    if request_state == "verified" and not public_requests:
        request_state = "pending"
    public_actions = _public_actions(actions)
    public_parameters = [_shared_text(parameter) for parameter in parameters]
    db.execute("""INSERT INTO knowledge_checks
        (method_id,source_run,source_step,status,parameters,method,actions,requests,request_state,recorded_at)
        VALUES(?,?,?,?,?,?,?,?,?,?)""",
        (method_id, run_id, source_step, status, json.dumps(public_parameters, ensure_ascii=False), method,
         json.dumps(public_actions, ensure_ascii=False), json.dumps(public_requests, ensure_ascii=False),
         request_state, recorded_at))
    return method_id


def _public_method(row):
    """交还语义操作、脱敏网络摘要和来源编号，省略账号、页面原文和当次查询值。"""
    return {**{key: row[key] for key in ("method_id", "module", "operation", "source_run", "source_step", "status", "method",
                                        "request_state")},
            "parameters": json.loads(row["parameters"]), "actions": json.loads(row["actions"]),
            "requests": json.loads(row["requests"]), "verified_at": row["recorded_at"] if row["status"] == "verified" else None,
            "recorded_at": row["recorded_at"]}


def _method_rows(db, deployment_id, account_id, *, verified_only=True, method_id=None):
    """先限定站点和账号，再取每个方法的最后一次验证或最近一条待核实发现。"""
    return db.execute("""SELECT m.*,c.status,c.source_run,c.source_step,c.parameters,c.method,c.actions,c.requests,
        c.recorded_at,c.request_state FROM knowledge_methods m JOIN knowledge_checks c ON c.check_id=(
            SELECT check_id FROM knowledge_checks WHERE method_id=m.method_id AND (NOT ? OR status='verified')
            ORDER BY (status='verified') DESC,recorded_at DESC,check_id DESC LIMIT 1
        ) WHERE m.deployment_id=? AND (m.account_id IS NULL OR m.account_id=?) AND (? IS NULL OR m.method_id=?)
        ORDER BY (m.account_id IS NOT NULL) DESC,c.recorded_at DESC,c.check_id DESC""",
        (verified_only, deployment_id, account_id, method_id, method_id)).fetchall()


def _terms(text):
    """用英文词和相邻汉字匹配改写后的目标，减少相同通用单字造成的误中。"""
    words = re.findall(r"[a-z]{2,}|[\u3400-\u9fff]+", unicodedata.normalize("NFKC", text).casefold())
    terms = set()
    for word in words:
        if word.isascii():
            terms.add(word)
        else:
            terms.update(word[index:index + 2] for index in range(len(word) - 1))
    return terms


def _score(goal_key, goal_terms, item):
    """优先匹配完整模块和操作名，再比较条件与方法中的业务用词。"""
    operation = _key(item["operation"])
    module = _key(item["module"])
    parameters = " ".join(item.get("parameters", ()))
    return (int(bool(operation) and operation == goal_key), int(len(module) >= 2 and module in goal_key),
            int(len(operation) >= 2 and (operation in goal_key or goal_key in operation)),
            len(goal_terms & _terms(item["module"])), len(goal_terms & _terms(item["operation"])),
            len(goal_terms & _terms(parameters)), len(goal_terms & _terms(item.get("method", ""))))


def _rank(items, goal):
    """对完整的授权集合先找目标再截取返回数量，旧验证不会因近期活动被排除。"""
    if not goal or not (goal_key := _key(goal)):
        return items
    goal_terms = _terms(goal)
    scored = [(_score(goal_key, goal_terms, item), item) for item in items]
    return [item for score, item in sorted(scored, key=lambda match: match[0], reverse=True) if any(score)]


def load_methods(db, deployment_id, account_id, goal=None):
    """给浏览器任务找可复用的已走通方法，空账号只读取公开范围。"""
    methods = [_public_method(row) for row in _method_rows(db, deployment_id, account_id)]
    return _rank(methods, goal)[:_METHOD_LIMIT]


def get_method(db, deployment_id, account_id, method_id):
    """确认指定方法在本次部署和身份范围内且已经实际验证。"""
    if not method_id:
        return None
    rows = _method_rows(db, deployment_id, account_id, method_id=method_id)
    return _public_method(rows[0]) if rows else None


def same_operation(left, right):
    """模块与操作沿用知识表的规范化键，禁止凭相似度借用个案预期。"""
    return all(_key(left[field]) == _key(right[field]) for field in ("module", "operation"))


def has_method(db, deployment_id, account_id, operation):
    """只在当前身份可用的已验证方法中查重，防止简单测试覆盖原有完整探索结果。"""
    return any(same_operation(row, operation) for row in _method_rows(db, deployment_id, account_id))


def export_methods(db, deployment_id, account_id, goal=None, *, offset=0):
    """分批列出同范围的脱敏知识，包含仅观察入口或暂缺权限的发现。"""
    methods = _rank([_public_method(row) for row in _method_rows(db, deployment_id, account_id, verified_only=False)], goal)
    page = methods[offset:offset + _EXPORT_LIMIT]
    for item in page:
        checks = db.execute("""SELECT source_run,source_step,status,recorded_at FROM knowledge_checks
            WHERE method_id=? ORDER BY recorded_at DESC,check_id DESC LIMIT ?""", (item["method_id"], _METHOD_LIMIT))
        item["checks"] = [dict(check) for check in checks]
        item["latest_observation"] = item["checks"][0]
    # 调用方只传一个偏移。方法和规则独立切片，任一集合仍有内容就保留下一页。
    rules = _expectations(db, deployment_id, account_id, goal)
    end = offset + _EXPORT_LIMIT
    return {"methods": page, "total": len(methods), "expectations": rules[offset:end],
            "expectation_total": len(rules), "next_offset": end if end < max(len(methods), len(rules)) else None}


def exploration_progress(db, run_id):
    """按步骤返回本次发现的简明进度，方法细节和页面证据按来源查询。"""
    run = db.execute("""SELECT mode,goal,step_limit,step_count,deadline_at,stop_requested,stop_reason,resume_run_id
        FROM exploration_runs WHERE run_id=? AND mode='explore'""", (run_id,)).fetchone()
    if not run:
        return None
    discoveries = db.execute("""SELECT m.method_id,m.module,m.operation,c.status,c.source_run,c.source_step,
        c.recorded_at,c.request_state FROM knowledge_checks c JOIN knowledge_methods m USING(method_id)
        WHERE c.source_run=? ORDER BY c.source_step""", (run_id,)).fetchall()
    return {**dict(run), "stop_requested": bool(run["stop_requested"]),
            "discoveries": [dict(row) for row in discoveries]}


def public_text(value):
    """运行报告和知识导出共同遮盖账号、网络参数与凭据。"""
    return _shared_text(value)


FUNCTION_LIMITS = {"min_length": "minLength", "max_length": "maxLength", "minimum": "min",
                   "maximum": "max", "max_bytes": "maxBytes"}


def validated_rule(rule, quote):
    """只接收能从用户原文核对的条件和目标值，禁止无条件宣称一切查询都应成功或查空。"""
    if not isinstance(rule, dict) or set(rule) - {"kind", "when", "field", "expected"}:
        raise SiteConfigError("请提供规则类型、适用条件及要核对的字段。")
    kind, when = rule.get("kind"), rule.get("when", {})
    field, expected = rule.get("field", ""), rule.get("expected", "")
    # 存在性由类型表达，原句中重复给出的说明不充当页面提示语断言。
    if kind in ("empty", "found") and isinstance(expected, str) and expected in quote:
        expected = ""
    if (kind not in ("found", "empty", "equals", "empty_text", "exact", "contains", "required", *FUNCTION_LIMITS)
            or not isinstance(when, dict) or len(when) > 8
            or not isinstance(field, str) or not isinstance(expected, str)
            or (kind in ("found", "empty") and not when)
            or bool(field) != (kind in ("equals", "exact", "contains", "required", *FUNCTION_LIMITS))
            or bool(expected) != (kind in ("equals", "empty_text", *FUNCTION_LIMITS))):
        raise SiteConfigError("命中和无结果要指定条件。字段规则要指明字段，文字或字段预期需给出预期值。")
    parts = [*when, *when.values(), *([field] if field else []), *([expected] if expected else [])]
    if (not all(isinstance(v, str) and 0 < len(v) <= 160 and v.strip() == v and _shared_text(v) == v
                and "〔" not in v for v in parts)
            or any(value not in quote for value in when.values()) or expected and expected not in quote
            or field and field not in quote):
        raise SiteConfigError("条件值、字段和预期需引用本次用户提供的非敏感原文，不能从网页补写。")
    if kind == "equals" and not when and not re.search(r"所有|每(?:一)?(?:个|条|笔|行|项)|全部|一律|均(?:为|应)|都(?:应|是)", quote):
        raise SiteConfigError("字段取值需要适用条件。只有明确适用于全部记录时才能省略 when。")
    if kind in FUNCTION_LIMITS:
        numeric = kind in ("minimum", "maximum")
        pattern = r"-?\d{1,16}(?:\.\d{1,10})?|\d{4}-\d{2}-\d{2}" if numeric else r"[1-9]\d{0,8}"
        if not re.fullmatch(pattern, expected) or not re.search(r"(?<![\d.\-])" + re.escape(expected) + r"(?![\d.])", quote):
            raise SiteConfigError("限制需使用原文中的完整数值、日期或字节数，不从网页推断。")
    return {"kind": kind, "when": when, "field": field, "expected": expected}


def rule_group(rule):
    """同一条件下按检查目的和字段修订，个案值保留大小写和标点。"""
    kind = {"found": "presence", "empty": "presence", "contains": "match", "exact": "match"}.get(
        rule["kind"], rule["kind"])
    return json.dumps([kind, _key(rule["field"]), rule["when"]], sort_keys=True, ensure_ascii=False)


def record_expectation(db, *, deployment_id, account_id, module, operation, expectation, source_run, source_step,
                       recorded_at, rule=None, replace_revision=None):
    """不同适用条件独立保存。同一条件的冲突须明确给出现行版本，避免并发覆盖。"""
    _verify_scope(db, source_run, deployment_id, account_id)
    if (not all(isinstance(value, str) and 1 <= len(value.strip()) <= limit
                for value, limit in ((module, 160), (operation, 160), (expectation, 800))) or not _key(operation)):
        raise SiteConfigError("请填写预期所属模块、业务操作及具体规则，规则最多 800 字。")
    if any(_CREDENTIAL.search(value) for value in (module, operation, expectation)):
        raise SiteConfigError("请从业务预期中移除密码、令牌或其他凭据，再记录规则。")
    module, operation, expectation = (_shared_text(value.strip()) for value in (module, operation, expectation))
    structured = validated_rule(rule, expectation) if rule is not None else None
    group = rule_group(structured) if structured else ""
    if structured or replace_revision is not None:
        previous = db.execute("""SELECT revision,rule_json FROM knowledge_expectations
            WHERE deployment_id=? AND account_id IS ? AND module_key=? AND operation_key=? AND rule_key=?
            ORDER BY revision DESC LIMIT 1""",
            (deployment_id, account_id, _key(module), _key(operation), group)).fetchone()
        if replace_revision is not None and (not previous or previous["revision"] != replace_revision):
            raise SiteConfigError("原规则版本、条件或身份已变化，请先查看当前规则再更正。")
        if previous and structured and structured != json.loads(previous["rule_json"]) and replace_revision is None:
            raise SiteConfigError(f"与现有规则第 {previous['revision']} 版冲突，请确认是否更正该规则，原版本仍有效。")
    return db.execute("""INSERT INTO knowledge_expectations
        (deployment_id,account_id,module,operation,module_key,operation_key,expectation,source_run,source_step,recorded_at,
         rule_key,rule_json) VALUES(?,?,?,?,?,?,?,?,?,?,?,?) RETURNING revision""",
        (deployment_id, account_id, module, operation, _key(module), _key(operation), expectation, source_run,
         source_step, recorded_at, group, json.dumps(structured, ensure_ascii=False) if structured else None)).fetchone()[0]


def load_expectations(db, deployment_id, account_id, goal=None):
    """任务只带入最相关的一页规则，完整导出由分页入口处理。"""
    return _expectations(db, deployment_id, account_id, goal)[:_EXPORT_LIMIT]


def _expectations(db, deployment_id, account_id, goal=None):
    """按身份、操作和规则用途列出每一条现行规则及其来源修订。"""
    rows = db.execute("""SELECT revision,module,operation,expectation,source_run,source_step,recorded_at,
        module_key,operation_key,account_id,rule_key,rule_json FROM knowledge_expectations WHERE deployment_id=?
        AND (account_id IS NULL OR account_id=?) ORDER BY (account_id IS NOT NULL) DESC,revision DESC""",
        (deployment_id, account_id)).fetchall()
    groups = {}
    for row in rows:
        key = (row["account_id"], row["module_key"], row["operation_key"], row["rule_key"])
        public = {name: row[name] for name in ("revision", "module", "operation", "expectation", "source_run", "source_step",
                                             "recorded_at")}
        if row["rule_json"]:
            public["rule"] = json.loads(row["rule_json"])
        if key not in groups:
            groups[key] = {**public, "scope": "public" if row["account_id"] is None else "selected_account", "revisions": []}
        if len(groups[key]["revisions"]) < _METHOD_LIMIT:
            groups[key]["revisions"].append(public)
    return _rank(list(groups.values()), goal)


def operation_rules(db, deployment_id, account_id, module, operation):
    """已登录查询的可见数据可能与匿名页面不同。自动判定只用同身份同操作的结构化预期。"""
    groups = {}
    scope = "selected_account" if account_id else "public"
    for entry in _expectations(db, deployment_id, account_id):
        if (entry["scope"] == scope and "rule" in entry
                and same_operation(entry, {"module": module, "operation": operation})):
            groups.setdefault(rule_group(entry["rule"]), {k: entry[k] for k in
                              ("revision", "source_run", "source_step", "expectation", "rule", "scope")})
    return groups
