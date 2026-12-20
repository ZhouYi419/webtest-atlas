"""按部署和用途维护认证接收方，供本机终端和对话内的私有卡共用。"""

import argparse
import hashlib
import ipaddress
import json
import os
import sqlite3
from contextlib import closing
from pathlib import Path
from tempfile import NamedTemporaryFile
from urllib.parse import urlsplit


def origin(url: str) -> str:
    """提取浏览器来源，保留非默认端口，拒绝用户信息和有歧义的主机名。"""
    try:
        parts = urlsplit(url)
        host = parts.hostname
        if (parts.scheme not in {"https", "http"} or not host or parts.username is not None
                or any(c in host for c in "\\*%") or any(c.isspace() for c in host)):
            return ""
        if ":" in host:
            host = f"[{host}]"
        port = parts.port
        suffix = f":{port}" if port is not None and port != (443 if parts.scheme == "https" else 80) else ""
        return f"{parts.scheme}://{host}{suffix}"
    except ValueError:
        return ""


def _loopback(url):
    """本机合成站允许两个回环端口互相认证，公网入口不得降级到本机 HTTP。"""
    host = urlsplit(url).hostname or ""
    if host == "localhost" or host.endswith(".localhost"):
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def private_origin(url):
    """私密字段只可在 HTTPS 或本机回环上使用。"""
    source = origin(url)
    return source if source.startswith("https://") or _loopback(source) else ""


def private_pair(source, target):
    """核对两个不同来源的传输边界。仅判定是否可交给本机确认，不授予登录或业务权限。"""
    return bool(source and target and source != target and source == private_origin(source)
                and target == private_origin(target) and source.split(":")[0] == target.split(":")[0]
                and _loopback(source) == _loopback(target))


def _rule(deployment, source, target, purpose):
    """授权只接受规范来源，拒绝带路径、通配符、查询参数或隐式协议转换的值。"""
    if not deployment or purpose not in ("login", "issue") or not private_pair(source, target):
        raise ValueError("请核对部署、登录页来源、接收方来源和用途。")
    return dict(deployment=deployment, source=source, target=target, purpose=purpose)


def _load(path):
    """配置缺失代表没有额外接收方，任何损坏都不能扩大权限。"""
    try:
        rules = json.loads(path.read_text(encoding="utf-8-sig"))
    except FileNotFoundError:
        return []
    if not isinstance(rules, list) or not all(isinstance(item, dict) for item in rules):
        raise ValueError("认证接收方配置格式无效。")
    return rules


def can_request(scope, source, target, purpose):
    """卡片只能确认终端也能登记的来源，不能为混合协议等无效目标开例外。"""
    if not scope:
        return False
    try:
        _rule(scope[1], source, target, purpose)
    except ValueError:
        return False
    return True


def permits(scope, source, target, purpose):
    """以本机私有通道绑定的配置和部署核对实际 POST，每次重读以支持即时撤销。"""
    if not scope:
        return False
    path, deployment = scope
    try:
        return _rule(deployment, source, target, purpose) in _load(Path(path))
    except (ValueError, OSError):
        return False


def receiver_changed(database, deployment, fields):
    """只有同一登录页和用途存在其他授权时才提示变化。配置损坏时仍可仅允许本次。"""
    try:
        rules = _load(database.with_suffix(".auth.json"))
    except (ValueError, OSError):
        return False
    return any(item.get("deployment") == deployment and item.get("source") == fields["source"]
               and item.get("purpose") == fields["use"] and item.get("target") != fields["target"]
               for item in rules)


def configure(database, run, target, purpose, *, revoke=False):
    """终端和卡片共用运行库的写事务，避免同时修改不同授权时相互覆盖。"""
    with closing(sqlite3.connect(database.resolve().as_uri() + "?mode=rw", uri=True)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        row = db.execute("SELECT deployment_id,login_origin FROM browser_tasks WHERE run_id=?", (run,)).fetchone()
        if not row:
            raise ValueError("找不到指定运行。")
        return update(database, *row, target, purpose, revoke=revoke)


def update(database, deployment, source, target, purpose, *, revoke=False):
    """调用方持有对应运行库写事务，先完整生成再替换本机授权文件。"""
    rule = _rule(deployment, source, target, purpose)
    path = database.with_suffix(".auth.json")
    rules = _load(path)
    updated = [item for item in rules if item != rule]
    if not revoke:
        updated.append(rule)
    with NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as temp:
        json.dump(updated, temp, indent=2)
        temp.write("\n")
    Path(temp.name).replace(path)
    return rule


def session_rules(database, db, session, *, revoke_id=None):
    """只列出当前对话实际使用的登录来源。撤销用本机重算的标识，客户端不能指定规则内容。"""
    domains = {(dep, source): env for dep, source, env in db.execute("""
        SELECT DISTINCT t.deployment_id,t.login_origin,d.environment
        FROM browser_tasks t JOIN deployments d USING(deployment_id)
        WHERE t.session_id=? AND t.login_origin IS NOT NULL""", (session,))}
    entries = []
    for item in _load(database.with_suffix(".auth.json")):
        if not all(isinstance(item.get(key), str) for key in ("deployment", "source", "target", "purpose")):
            continue
        scope = item["deployment"], item["source"]
        if scope not in domains:
            continue
        key = hashlib.sha256(json.dumps(item, sort_keys=True).encode()).hexdigest()
        if key == revoke_id:
            update(database, *scope, item["target"], item["purpose"], revoke=True)
            continue
        entries.append(dict(id=key, source=item["source"], target=item["target"], purpose=item["purpose"],
                            environment=domains[scope]))
    return entries


def main():
    """本机按运行号显式登记或撤销单个用途，没有对应的模型工具。"""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("operation", choices=("grant", "revoke"))
    parser.add_argument("--run", required=True)
    parser.add_argument("--target", required=True)
    parser.add_argument("--purpose", choices=("login", "issue"), required=True)
    args = parser.parse_args()
    database = Path(os.environ.get("WEBTEST_ATLAS_DB", ".local/atlas.sqlite3"))
    try:
        rule = configure(database, args.run, args.target, args.purpose, revoke=args.operation == "revoke")
    except (ValueError, OSError, sqlite3.Error):
        parser.error("无法更新认证接收方。请检查运行号、来源、配置格式及权限。")
    print(args.operation, rule["source"], "->", rule["target"], rule["purpose"])


if __name__ == "__main__":
    main()
