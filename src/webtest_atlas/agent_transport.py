"""在仅本机可达的连接上，把运行操作交给持有 Chromium 的独立进程。"""

import hmac
import json
import os
import secrets
import socket
import subprocess
import sys
import threading
from pathlib import Path
from time import monotonic


class BrowserTaskError(Exception):
    """可交给当前用户的固定原因；不携带驱动诊断、调用参数或页面原文。"""


class WorkerTimeout(BrowserTaskError):
    """原调用可能仍在工作进程中处理。只有观察操作可在同一次任务中继续查询。"""


class ControlDenied(BrowserTaskError):
    """操作未获许可，保留原运行；重复被拒时通知宿主中止自动重试。"""

    def __init__(self, reason, repeated=False):
        """只传递执行端生成的说明和重试状态，不透传页面数据。"""
        super().__init__(reason)
        self.repeated = repeated


_UNAVAILABLE = "当前任务的浏览器已关闭或中断，请从站点重新打开。"
_LIMIT = 16 * 1024 * 1024
# 观察超时只需要继续查询，给宿主留出返回进度的时间。写入要等到核对和恢复完成。
_REPLY_SECONDS = {"wait_for_render": 45, "functional_snapshot": 115, "functional_case": 405}


def _encode(value: dict) -> bytes:
    """将一次本机调用编码为一行 JSON，换行和其他用户输入保留在字符串内。"""
    return json.dumps(value, ensure_ascii=True, separators=(",", ":")).encode() + b"\n"


def _decode(stream) -> dict:
    """限制每个传输包的大小并要求完整 JSON 对象，避免半包触发操作。"""
    line = stream.readline(_LIMIT + 1)
    if not line.endswith(b"\n") or len(line) > _LIMIT:
        raise ValueError("无效的本机消息")
    packet = json.loads(line)
    if not isinstance(packet, dict):
        raise ValueError("无效的本机消息")
    return packet


def _proof(token: str, side: str, challenge: str) -> str:
    """分别为服务端和客户端计算一次性身份凭证，不把能力原值送上连接。"""
    return hmac.digest(token.encode(), (side + challenge).encode(), "sha256").hex()


def launch_worker() -> dict:
    """启动独立运行进程，通过私有标准输出领取本机地址和随机能力值。"""
    env = os.environ.copy()
    # 宿主给 Node 设置的运行参数及调试日志不适用于处理私有输入的浏览器驱动。
    for key in ("NODE_OPTIONS", "ATLAS_ORIGINAL_NODE_OPTIONS", "PWDEBUG", "DEBUG"):
        env.pop(key, None)
    source = str(Path(__file__).resolve().parents[1])
    env["PYTHONPATH"] = os.pathsep.join(filter(None, (source, env.get("PYTHONPATH"))))
    process = subprocess.Popen(
        [sys.executable, "-m", "webtest_atlas.agent_browser", "--worker"],
        stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0), env=env,
    )
    ready = threading.Event()
    handle = {}

    def receive_address():
        """只读取该子进程的一份能力信息，允许父进程在启动异常时限时退出。"""
        try:
            with process.stdout as stream:
                handle.update(_decode(stream))
        except (OSError, ValueError):
            pass
        finally:
            ready.set()

    threading.Thread(target=receive_address, daemon=True).start()
    # Windows venv 的 python.exe 是启动器，实际持有 socket 的解释器另有 PID。
    if not ready.wait(20) or not isinstance(handle.get("pid"), int) or not handle.get("token"):
        process.kill()
        process.wait(10)
        raise BrowserTaskError("本机浏览器工作进程未能启动。")
    # 保留 Popen 直到它实际退出，也回收非 Windows 系统的子进程。
    threading.Thread(target=process.wait, daemon=True).start()
    return handle


def call_worker(handle: dict, operation: str, **arguments):
    """只向回环端口发送已持有能力的任务指令，功能用例需留出独立回读和恢复时间。"""
    try:
        with socket.create_connection(("127.0.0.1", handle["port"]), timeout=4) as connection:
            with connection.makefile("rb") as stream:
                # 工作进程意外退出后端口可能被其他进程复用，私有参数只发送给原工作进程。
                challenge = secrets.token_hex(24)
                connection.sendall(_encode({"challenge": challenge}))
                hello = _decode(stream)
                if not hmac.compare_digest(_proof(handle["token"], "server", challenge), hello["proof"]):
                    raise BrowserTaskError(_UNAVAILABLE)
                request = _encode({"proof": _proof(handle["token"], "client", hello["challenge"]),
                                   "operation": operation, "arguments": arguments})
                if len(request) > _LIMIT:
                    raise BrowserTaskError("任务的本地数据过大，无法传给浏览器。")
                # 三次独立回读各最多 100 秒，两次写操作各 30 秒，另留控件核验及脱敏截图时间。
                connection.settimeout(_REPLY_SECONDS.get(operation, 65))
                connection.sendall(request)
                reply = _decode(stream)
        if "error" in reply:
            if "repeated" in reply:
                raise ControlDenied(reply["error"], reply["repeated"])
            raise BrowserTaskError(reply["error"])
        return reply["result"]
    except TimeoutError:
        raise WorkerTimeout("本机浏览器工作进程响应超时，结果仍待核实。请观察原窗口，不能重发操作。") from None
    except (OSError, ValueError, KeyError, TypeError):
        raise BrowserTaskError(_UNAVAILABLE) from None


def serve(dispatch, *, tick=None, pump=None) -> None:
    """在同一线程串行处理私有命令、浏览器网络事件和任务到期检查，避免等待宿主期间阻断页面。"""
    token = secrets.token_urlsafe(32)
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen(8)
        listener.settimeout(.025 if pump else 1)
        sys.stdout.buffer.write(_encode({"port": listener.getsockname()[1], "token": token, "pid": os.getpid()}))
        sys.stdout.buffer.flush()
        sys.stdout.close()
        deadline = monotonic() + 60
        next_check = monotonic()
        while monotonic() < deadline:
            if tick and monotonic() >= next_check:
                if tick():
                    return
                next_check = monotonic() + 1
            try:
                connection, _ = listener.accept()
            except TimeoutError:
                # 同步 Playwright 只在驱动调用期间向 Python 分发事件。阻塞等待模型会暂停所有路由。
                if pump:
                    pump()
                continue
            with connection:
                try:
                    connection.settimeout(4)
                    with connection.makefile("rb") as stream:
                        challenge = _decode(stream).get("challenge")
                        if not isinstance(challenge, str) or len(challenge) != 48:
                            continue
                        nonce = secrets.token_hex(24)
                        connection.sendall(_encode({"proof": _proof(token, "server", challenge), "challenge": nonce}))
                        request = _decode(stream)
                    supplied = request.get("proof")
                    if not isinstance(supplied, str) or not hmac.compare_digest(_proof(token, "client", nonce), supplied):
                        continue
                    operation = request["operation"]
                    deadline = monotonic() + 3600
                    try:
                        reply = {"result": dispatch(operation, request["arguments"])}
                    except BrowserTaskError as exc:
                        reply = {"error": str(exc)}
                        if isinstance(exc, ControlDenied):
                            reply["repeated"] = exc.repeated
                    except (ValueError, KeyError, TypeError):
                        # 已鉴权的操作处理失败与客户端握手中断分开，错误细节可能含私密输入。
                        reply = {"error": "浏览器工作进程处理指令失败，未确认结果，请核实原页面。"}
                    if operation == "close":
                        # 关闭命令已经鉴权并执行。即使宿主抢先断开，也必须退出并释放浏览器。
                        try:
                            connection.sendall(_encode(reply))
                        except OSError:
                            return
                        return
                    connection.sendall(_encode(reply))
                except (OSError, ValueError, KeyError, TypeError):
                    # 错误或中途退出的客户端不会影响下一次已授权的调用。
                    continue
