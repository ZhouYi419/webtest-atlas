"""通过 DSH stdio 入口启动 Atlas 工具。"""

import os
import runpy


def restore_driver_options() -> None:
    """子进程启动后恢复调用方原有的 Node 选项，让 Playwright 使用自己的驱动权限。"""
    if os.environ.pop("ATLAS_RESTORE_DRIVER_OPTIONS", None) == "1":
        inherited = os.environ.pop("ATLAS_ORIGINAL_NODE_OPTIONS", None)
        if inherited is None:
            os.environ.pop("NODE_OPTIONS", None)
        else:
            os.environ["NODE_OPTIONS"] = inherited


if __name__ == "__main__":
    restore_driver_options()
    # 仅 DSH 启动的工具要求会话接收浏览器，独立 MCP 客户端没有本机守卫的绑定回执。
    os.environ["WEBTEST_ATLAS_DSH_BINDING"] = "1"
    runpy.run_module("webtest_atlas", run_name="__main__")
