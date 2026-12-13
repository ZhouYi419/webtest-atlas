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


class ControlDenied(BrowserTaskError):
    """操作未获许可，保留原运行；重复被拒时通知宿主中止自动重试。"""

    def __init__(self, reason, repeated=False):
        """只传递执行端生成的说明和重试状态，不透传页面数据。"""
        super().__init__(reason)
        self.repeated = repeated


_UNAVAILABLE = "当前任务的浏览器已关闭或中断，请从站点重新打开。"
_LIMIT = 16 * 1024 * 1024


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
    """只向回环端口发送已持有能力的任务指令；网络及编码错误使用固定提示。"""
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
                connection.settimeout(65)
                connection.sendall(request)
                reply = _decode(stream)
        if "error" in reply:
            if "repeated" in reply:
                raise ControlDenied(reply["error"], reply["repeated"])
            raise BrowserTaskError(reply["error"])
        return reply["result"]
    except (OSError, ValueError, KeyError, TypeError):
        raise BrowserTaskError(_UNAVAILABLE) from None


def serve(dispatch) -> None:
    """串行运行私有命令，关闭或长期无人操作时退出；不记录请求和响应。"""
    token = secrets.token_urlsafe(32)
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen(8)
        listener.settimeout(5)
        sys.stdout.buffer.write(_encode({"port": listener.getsockname()[1], "token": token, "pid": os.getpid()}))
        sys.stdout.buffer.flush()
        sys.stdout.close()
        deadline = monotonic() + 60
        while monotonic() < deadline:
            try:
                connection, _ = listener.accept()
            except TimeoutError:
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
                    connection.sendall(_encode(reply))
                    if operation == "close":
                        return
                except (OSError, ValueError, KeyError, TypeError):
                    # 错误或中途退出的客户端不会影响下一次已授权的调用。
                    continue
