"""comfyui-mcp-bridge —— 让 AI 通过 MCP 协议驱动 ComfyUI。

安装：把本仓库（仓库根即节点包，含本 ``__init__.py``）克隆 / 放到 ``ComfyUI/custom_nodes/`` 下，
重启 ComfyUI。用 ComfyUI-Manager「Install via Git URL」安装时，仓库会被克隆到
``custom_nodes/<repo-name>/``，无需再复制子目录。
启动日志里应该能看到 ``[MCP Bridge] 已注册 6 个节点``。
"""

from __future__ import annotations

import logging

from .nodes import NODE_CLASS_MAPPINGS, NODE_DISPLAY_NAME_MAPPINGS

__version__ = "1.0.0"

logger = logging.getLogger("comfyui_mcp_bridge")

# 注册 /mcp/* 控制面路由。放在 try 里：即使路由注册失败，节点本身也要能用。
try:
    from server import PromptServer  # type: ignore
except ImportError:
    # 不在 ComfyUI 进程里（比如跑单测或工具脚本），静默跳过
    PromptServer = None  # type: ignore
    logger.debug("[MCP Bridge] 未检测到 ComfyUI server 模块，跳过路由注册")

if PromptServer is not None:
    try:
        from .routes import API_PREFIX, register

        if PromptServer.instance is not None:
            register(PromptServer.instance.routes)
            logger.info("[MCP Bridge] 控制面路由已挂载于 %s/*", API_PREFIX)
        else:
            logger.warning("[MCP Bridge] PromptServer 尚未初始化，跳过路由注册")
    except Exception as exc:  # noqa: BLE001
        logger.warning(
            "[MCP Bridge] 控制面路由注册失败（节点仍可正常使用）: %s", exc, exc_info=True
        )

# MCP over HTTP：把工具直接挂在 ComfyUI 自己的端口上，客户端只需一个 URL。
# 单独 try：这条挂不上时，控制面和节点都还要能用。
if PromptServer is not None and PromptServer.instance is not None:
    try:
        from .http_mcp import register as register_http_mcp

        register_http_mcp(PromptServer.instance.routes)
    except Exception as exc:  # noqa: BLE001
        logger.warning("[MCP Bridge] MCP HTTP 端点注册失败: %s", exc, exc_info=True)

logger.info(
    "[MCP Bridge] 已注册 %d 个节点: %s",
    len(NODE_CLASS_MAPPINGS),
    ", ".join(sorted(NODE_CLASS_MAPPINGS)),
)

__all__ = [
    "NODE_CLASS_MAPPINGS",
    "NODE_DISPLAY_NAME_MAPPINGS",
    "__version__",
]
