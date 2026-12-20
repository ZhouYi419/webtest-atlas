"""通过 DSH 的 MCP 入口读取用户指定的网站、执行已配置的登录及查询运行。"""

import asyncio
import os
import re
import sqlite3
import sys
from pathlib import Path
from typing import Literal
from uuid import UUID

from mcp.server.fastmcp import FastMCP
from pydantic import BaseModel, Field

from .browser import PageFailure, read_page
from . import browser_tasks, query_knowledge, query_testing
from .agent_browser import BrowserTaskError
from .agent_transport import ControlDenied
from .functional_plan import FunctionalSpec
from .site_config import SiteConfigError
from .landing import canonical_entry, read_landing
from .login import start_login
from .store import RunStoreVersionError, SiteSelectionError, Store, _utc_now


mcp = FastMCP("atlas")


def open_store() -> Store:
    """打开本项目运行库，使不同 DSH 聊天可按同一个 ID 查询。"""
    return Store(Path(os.environ.get("WEBTEST_ATLAS_DB", ".local/atlas.sqlite3")))


def demo_url() -> str:
    """将运维配置的端口转换为本轮唯一获准的回环首页。"""
    port = int(os.environ.get("WEBTEST_ATLAS_DEMO_PORT", "18765"))
    if not 1 <= port <= 65535:
        raise ValueError("示例站端口无效")
    return f"http://127.0.0.1:{port}/"


def run_read(target: str | None) -> dict:
    """登记运行并执行获准的读取；目标相同的并发请求复用执行中的运行。"""
    store = open_store()
    try:
        allowed_url = demo_url()
    except ValueError:
        allowed_url = None
    # 仅将项目自有地址作为去重键。用户输入的越界目标不进入库和步骤记录。
    key = allowed_url if target is None or target == allowed_url else None
    run_id, should_execute = store.begin_read(key)
    try:
        if should_execute:
            finish_read(store, run_id, target, allowed_url)
        record = store.get(run_id)
        if record is None:
            return {"run_id": run_id, "status": "error", "reason": "原运行记录已不可用。请核对运行库。"}
        return record
    except (sqlite3.Error, OSError):
        return {"run_id": run_id, "status": "error",
                "reason": "运行库读写失败。请检查空间与权限，重启工具后用此 ID 核对记录。"}


def finish_read(store: Store, run_id: str, target: str | None, allowed_url: str | None) -> None:
    """读取主文档并记录脱敏的具体诊断，仅成功结果携带允许输出的实际文本。"""
    if allowed_url is None:
        store.finish(run_id, "error", "示例站端口配置无效。请使用 1 至 65535 的整数端口后重试。")
        return
    try:
        observed = read_page(allowed_url if target is None else target, allowed_url)
    except PageFailure as exc:
        status = "error" if exc.code == "browser_error" else "blocked"
        store.finish(run_id, status, str(exc))
    except Exception as exc:
        # 避免把含请求地址、进程参数或页面内容的异常文本发给模型。
        store.finish(run_id, "error", f"读取器异常中断（{type(exc).__name__}）。请核对本机环境后重试。")
    else:
        detail = f"Chromium 读到标题「{observed['title']}」及可见标志「{observed['marker']}」。"
        store.finish(run_id, "read", detail, title=observed["title"], marker=observed["marker"])


@mcp.tool()
async def read_demo_page(target: str | None = None) -> dict:
    """用 Chromium 只读打开已配置的本地示例后台首页，返回运行 ID、实读结果及步骤。默认无需填写地址。"""
    try:
        # Playwright 同步驱动须在 DSH 所用的异步事件循环之外运行。
        return await asyncio.to_thread(run_read, target)
    except RunStoreVersionError as exc:
        return {"status": "error", "reason": str(exc)}
    except (sqlite3.Error, OSError):
        return {"status": "error", "reason": "无法读写运行库。请核对数据库结构、目录权限与剩余空间后重试。"}


def environment_label(value: str | None) -> str | None:
    """规范化已指明的环境名，保留缺省状态以便从已保存的站点查找候选。"""
    label = (value or "").strip()
    if not label:
        return None
    if not re.fullmatch(r"[\w\- ]{1,40}", label):
        raise ValueError("环境名称请使用简短的文字、数字、空格、下划线或连字符。")
    return label + "环境" if label in {"测试", "生产", "预发", "开发"} else label


def checked_site_name(value: str) -> str:
    """保留用户给的站点名称，拒绝空白名称和疑似网址或凭据的特殊分隔符。"""
    name = value.strip()
    if not re.fullmatch(r"[\w][\w .\-]{0,63}", name):
        raise ValueError("站点名请使用 1 到 64 个文字、数字、空格、点、下划线或连字符。")
    return name


def run_open_site(url: str | None, environment: str | None, site_name: str | None = None) -> dict:
    """绑定或解析当前部署后领取读取任务，按实际运行时的入口保存页面证据。"""
    try:
        label = environment_label(environment)
        entry = canonical_entry(url) if url is not None else None
        store = open_store()
        if site_name is not None:
            site_name = checked_site_name(site_name)
            run_id, execute, entry = store.prepare_named_read(site_name, label, entry)
        elif entry is not None:
            run_id, execute = store.begin_site_read(entry, label)
        else:
            return {"status": "blocked", "reason": "请给出网址，或已记住的站点名。"}
    except SiteSelectionError as exc:
        return exc.result
    except (PageFailure, ValueError) as exc:
        return {"status": "blocked", "reason": str(exc)}
    if execute:
        try:
            page = read_landing(entry)
        except PageFailure as exc:
            store.finish(run_id, "error" if exc.code == "browser_error" else "blocked", str(exc))
        except Exception as exc:
            # 驱动或解析器的意外错误也要结束本次运行，防止下次重试复用卡住的记录或回显页面原文。
            store.finish(run_id, "error", f"页面读取意外中断（{type(exc).__name__}）。请重新发起读取。")
        else:
            detail = f"Chromium 已打开入口页，HTTP {page['http_status']}。"
            if page["title"]:
                detail += f" 页面标题「{page['title']}」。"
            if page["marker"]:
                detail += f" 可见标题「{page['marker']}」。"
            if page["password_field"]:
                detail += " 页面上有可见的密码输入框。本次仅读取公开内容，如需登录可直接要求登录此站点。"
            store.finish(run_id, "read", detail, title=page["title"], marker=page["marker"])
    result = store.get(run_id)
    if result is None:
        raise sqlite3.DatabaseError("无法查回刚登记的运行。")
    return result


@mcp.tool()
async def open_site(url: str | None = None, environment: str | None = None, site_name: str | None = None) -> dict:
    """按网址匿名打开首页。用户给站点名时一并记住；按已知名称打开时仅传 site_name，可附 environment。"""
    try:
        return await asyncio.to_thread(run_open_site, url, environment, site_name)
    except RunStoreVersionError as exc:
        return {"status": "error", "reason": str(exc)}
    except (sqlite3.Error, OSError):
        return {"status": "error", "reason": "站点记录读写失败。请核对本机运行库、目录权限及剩余空间。"}


async def browser_call(function, *args, **kwargs) -> dict:
    """把阻塞的浏览器 I/O 移出 MCP 事件循环，限制向对话公开的错误内容。"""
    try:
        return await asyncio.to_thread(function, open_store(), *args, **kwargs)
    except RunStoreVersionError as exc:
        return {"status": "error", "reason": str(exc)}
    except SiteSelectionError as exc:
        return {**exc.result, **({"run_id": args[0]} if function is browser_tasks.step_task else {})}
    except (BrowserTaskError, SiteConfigError, PageFailure) as exc:
        if function in {browser_tasks.step_task, browser_tasks.finish_task}:
            record = open_store().get(args[0])
            if record and record["finished_at"]:
                return record
            result = {"run_id": args[0], "status": "needs_attention", "reason": str(exc)}
            if isinstance(exc, ControlDenied):
                result["recovery"] = "stop_retry" if exc.repeated else "keep_run"
            return result
        return {"status": "needs_attention", "reason": str(exc)}
    except (sqlite3.Error, OSError):
        return {"status": "error", "reason": "本机未能访问浏览器或保存运行，请按原运行编号查看步骤。"}


class Discovery(BaseModel):
    """把一次页面发现交给执行端核对，证据引用当前页面可见原文。"""

    module: str
    operation: str
    status: Literal["verified", "observed", "denied", "pending"]
    evidence: str | list[str]
    parameters: list[str] = Field(default_factory=list)
    method: str = ""


@mcp.tool()
async def atlas_start_task(url: str | None = None, site_name: str | None = None, environment: str | None = None,
                           login: bool = False, new_account: bool = False, account_number: int | None = None,
                           previous_run_id: str | None = None,
                           login_method: Literal["password", "verification_code"] | None = None,
                           account_label: str | None = None, account_ref: str | None = None,
                           deployment_id: str | None = None, all_sites: bool = False, site_names: list[str] | None = None,
                           mode: Literal["task", "explore", "test"] = "task", goal: str | None = None,
                           max_steps: int | None = None, max_seconds: int | None = None,
                           resume_run_id: str | None = None) -> dict:
    """按部署和账号开始。测页面查询或只读核对表单展示用 mode=test，了解模块用 explore，查一条用 task。goal 写模块和操作，省略本次编号。测试和探索可指定预算。续查探索仅传 mode=explore 和原 resume_run_id。明确登录传 login=true，方式明确时传 password 或 verification_code。account_label 只传点名的公开别名。previous_run_id 可沿用原部署。"""
    if login_method and not login:
        return {"status": "blocked", "reason": "指定登录方式时需要同时指定 login=true。"}
    try:
        site_name = checked_site_name(site_name) if site_name else None
        if site_names is not None:
            site_names = [checked_site_name(name) for name in site_names]
        environment = environment_label(environment)
    except ValueError as exc:
        return {"status": "blocked", "reason": str(exc)}
    return await browser_call(browser_tasks.start_task, url, site_name, environment, login, new_account, account_number,
                              previous_run_id=previous_run_id, login_method=login_method,
                              account_label=account_label, account_ref=account_ref,
                              deployment_id=deployment_id, all_sites=all_sites, site_names=site_names,
                              mode=mode, goal=goal, max_steps=max_steps, max_seconds=max_seconds,
                              resume_run_id=resume_run_id)


@mcp.tool()
async def atlas_browser_step(run_id: str, action: str, ref: str | None = None, value: str | None = None,
                             tab: int | None = None, username_ref: str | None = None,
                             password_ref: str | None = None, environment: str | None = None,
                             method_refs: dict[Literal["password", "verification_code"], str] | None = None,
                             code_refs: list[str] | None = None, discovery: Discovery | None = None,
                             method_id: str | None = None, plan: query_testing.TestPlan | None = None,
                             scenario: int | None = None, issue: Literal["blocked", "error", "undetermined"] | None = None,
                             capture: bool = False, functional: FunctionalSpec | None = None) -> dict:
    """操作当前页面。测试业务功能优先 plan_function 传 functional={module:当前模块}。按页面证据可指定 fields、exclude、submit、autosave、conversation、depth，测试执行端将自动设计用例、开本机授权卡、合成数据、验证并恢复。只读展示才用 plan_tests 的 plan 按 query_view.form_controls 标签登记 kind=form、field、control，不传 conditions。check_test 不传 scenario 核对全部待办，不要代为写入。列表实际查询后逐一 check_test 传 scenario 序号（从 1 开始），仅受阻或未判定时传 issue 和 value 原因，成功要截图传 capture=true。最后 finish_tests，展示 test.report_text 及异常。真人要求停止测试时 stop_tests。use_method 传本次知识中选中的 method_id。checkpoint 传 discovery，走通查询立即保存 verified（method 写导航、条件和结果读法），看到入口用 observed，明确缺权用 denied，待确认用 pending。探索完成用 finish_exploration，用户要求停止用 stop_exploration。常规操作用实际快照引用。悬停展开菜单用 hover，滑块用 set_slider，图注图片用 click。加载用 observe。用户回复后可 continue_render 或 cancel_render。choose_login 确定方式及账号，credentials 指明身份字段。账号格式错误用 correct_account，密码被拒用 retry_credentials，两者传错误原文 value 和当前 username_ref、password_ref。submit_login 用当前实际登录按钮 ref 提交本次表单，send_code 在标准验证码框旁首次发码，request_code 开本机卡接收验证码，confirm_login 核对受保护页面原文。"""
    try:
        environment = environment_label(environment)
    except ValueError as exc:
        return {"status": "blocked", "reason": str(exc)}
    return await browser_call(browser_tasks.step_task, run_id, action, ref, value, tab, username_ref, password_ref,
                              environment, method_refs=method_refs, code_refs=code_refs,
                              discovery=discovery.model_dump() if discovery else None, method_id=method_id,
                              plan=plan.model_dump() if plan else None, scenario=scenario, issue=issue, capture=capture,
                              functional=functional.model_dump() if functional else None)


@mcp.tool()
async def atlas_finish_task(run_id: str, outcome: str, evidence: str | list[str], method: str | None = None,
                            auth_evidence: str | list[str] | None = None, auth_unconfirmed: str | None = None) -> dict:
    """以最近页面原文结束。outcome 为 found/empty/denied/invalid_credentials/mismatch/authenticated/blocked。本次登录后查询还须给受保护页原文 auth_evidence 或先 confirm_login。确实无法核实登录时提供 auth_unconfirmed 原因。"""
    record = await browser_call(browser_tasks.finish_task, run_id, outcome, evidence, method, auth_evidence,
                                auth_unconfirmed=auth_unconfirmed)
    # 结束时只返回本次结论；历史详情由 get_run 按需查询，避免再次发送整段操作过程。
    return {key: value for key, value in record.items() if key != "steps"}


@mcp.tool()
def atlas_project_knowledge(run_id: str, action: Literal["view", "export", "remember_expectation"] = "view",
                            goal: str | None = None, offset: int = 0, module: str | None = None,
                            operation: str | None = None, expectation: str | None = None,
                            rule: query_testing.QueryRule | None = None, temporary: bool = False,
                            replace_revision: int | None = None, recheck_step: int | None = None) -> dict:
    """查看或分页导出原运行范围内的知识。明确业务预期用 remember_expectation，传 module、operation、expectation 用户原文和 rule。仅本次传 temporary，更正传 replace_revision，补判传原结果 recheck_step。"""
    try:
        run = str(UUID(run_id))
        if offset < 0 or (goal is not None and not 1 <= len(goal.strip()) <= 160):
            raise ValueError("请提供有效的知识目标或分页位置。")
        store = open_store()
        with store._transaction(mode="rw" if action == "remember_expectation" else "ro") as db:
            scope = db.execute("""SELECT t.deployment_id,d.environment,t.authenticated,t.account_id,s.site_name,r.kind
                FROM browser_tasks t JOIN deployments d USING(deployment_id) JOIN runs r USING(run_id)
                LEFT JOIN site_entries s USING(deployment_id) WHERE t.run_id=?""", (run,)).fetchone()
            if scope is None:
                return {"status": "not_found", "reason": "找不到对应的浏览器任务。请核对运行号。"}
            deployment = scope["deployment_id"]
            account = scope["account_id"] if scope["authenticated"] else None
            if action == "remember_expectation":
                if (not module or not operation or not expectation or (scope["account_id"] and not account)
                        or rule and scope["kind"] == "login" and not account):
                    return {"status": "blocked", "reason": "请先核实运行身份，并提供模块、操作和用户明确给出的预期。"}
                if (temporary or recheck_step is not None) and not rule or temporary and replace_revision is not None:
                    raise SiteConfigError("仅本次和补判需要结构化规则，仅本次不能修订长期规则。")
                if rule:
                    query_testing.verify_rule_scope(db, run, module, operation)
                now = _utc_now()
                detail = "已接收仅本次使用的预期。" if temporary else "已记录用户在对话中提供的业务预期。"
                source_step = store._step(db, run, "read", detail, now)
                structured = query_knowledge.validated_rule(rule.model_dump(), expectation) if rule else None
                revision = None
                if not temporary:
                    revision = query_knowledge.record_expectation(db, deployment_id=deployment, account_id=account,
                        module=module, operation=operation, expectation=expectation, source_run=run,
                        source_step=source_step, recorded_at=now, rule=structured, replace_revision=replace_revision)
                response = {"status": "temporary" if temporary else "saved", "run_id": run, "revision": revision,
                            "source_step": source_step}
                if temporary or recheck_step is not None:
                    entry = {"rule": structured, "scope": "temporary" if temporary else "selected_account" if account else "public",
                             "source_run": run, "source_step": source_step, "revision": revision,
                             "expectation": query_knowledge.public_text(expectation)}
                    supplement = query_testing.apply_rule(store, db, run, module, operation, entry, temporary=temporary,
                                                          recheck_step=recheck_step)
                    if supplement:
                        response["assessment"] = supplement
                return response
            export = query_knowledge.export_methods(db, deployment, account, goal, offset=offset)
            return {"status": "exported" if action == "export" else "read", "run_id": run,
                    "site_name": scope["site_name"], "environment": scope["environment"], **export}
    except (ValueError, SiteConfigError) as exc:
        return {"status": "needs_attention", "reason": str(exc)}
    except RunStoreVersionError as exc:
        return {"status": "error", "reason": str(exc)}
    except (sqlite3.Error, OSError):
        return {"status": "error", "reason": "本机未能读取或更新已保存的知识。"}


@mcp.tool()
def update_site_address(site_name: str, url: str, environment: str | None = None) -> dict:
    """用户明确要求改地址时更新已记住的公开入口，返回原地址与新地址。未点明环境时省略 environment。"""
    try:
        name = checked_site_name(site_name)
        label = environment_label(environment)
        entry = canonical_entry(url)
        return open_store().update_site_address(name, label, entry)
    except RunStoreVersionError as exc:
        return {"status": "error", "reason": str(exc)}
    except SiteSelectionError as exc:
        return exc.result
    except (PageFailure, ValueError) as exc:
        return {"status": "blocked", "reason": str(exc)}
    except (sqlite3.Error, OSError):
        return {"status": "error", "reason": "站点地址更新失败。请核对本机运行库、目录权限及剩余空间。"}


@mcp.tool()
async def login_site() -> dict:
    """登录本机配置的测试站并验证账号。人工挑战在 Chromium 中完成，按返回的运行 ID 查询进度。"""
    try:
        store = open_store()
        return await asyncio.to_thread(start_login, store)
    except RunStoreVersionError as exc:
        return {"status": "error", "reason": str(exc)}
    except (sqlite3.Error, OSError, RuntimeError):
        return {"status": "error", "reason": "无法启动登录任务。请核对本机环境、运行库与目录权限后重试。"}


@mcp.tool()
def get_run(run_id: str) -> dict:
    """按完整运行 ID 读取 test.report_text 实测链路、逐项预期和实际结果及证据步骤，不重访被测站点。"""
    try:
        key = str(UUID(run_id.strip()))
    except ValueError:
        return {"status": "invalid_id", "reason": "运行 ID 格式有误，请复制读取结果中的完整 ID。"}
    try:
        store = open_store()
        record = store.get(key)
        if record and (record.get("exploration") or record.get("test")) and not record["finished_at"]:
            # 先由历史查询收尾中断，再处理已经不能受理的待办。
            record = browser_tasks.pending_stop(store, key) or record
    except RunStoreVersionError as exc:
        return {"status": "error", "reason": str(exc)}
    except (sqlite3.Error, OSError):
        return {"status": "error", "reason": "无法查询运行库。请核对数据库结构、目录权限与剩余空间后重试。"}
    if record is None:
        return {"status": "not_found", "reason": "未找到这次运行。请核对 ID 与项目数据目录。"}
    return record


if __name__ == "__main__":
    # 消息框可在首次工具调用前申请身份引用，主宿主负责准备匹配版本的运行库。
    try:
        open_store()
    except RunStoreVersionError as exc:
        print(str(exc), file=sys.stderr)
    except (OSError, sqlite3.Error):
        print("Atlas 运行库未能初始化，工具调用时将重新核对本机存储。", file=sys.stderr)
    mcp.run(transport="stdio")
