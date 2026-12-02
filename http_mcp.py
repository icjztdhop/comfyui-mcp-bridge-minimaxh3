"""MCP over HTTP —— 客户端只要连这一个端口，就是全部。

为什么要有这个
--------------
stdio 版（``mcp_server.py``）要求客户端能跑一个 Python 子进程，再由它去
HTTP 打 ComfyUI 的十几个端点。现实中经常不成立：客户端可能只是个网页、
可能在一台装不了 Python 的机器上、也可能 ComfyUI 前面只有一个放行的端口。

所以这里把 MCP 直接挂在 ComfyUI 自己的端口上：

    POST /mcp    JSON-RPC 请求（initialize / tools/list / tools/call / ping）
    GET  /mcp    SSE 流或能力自述
    DELETE /mcp  结束会话

客户端配置里只写一个 URL 就够，没有第二条通道。

协议实现说明
------------
MCP 的 Streamable HTTP transport 本质是 **JSON-RPC 2.0 over HTTP**。
官方 SDK 的 ``streamable_http`` 是 ASGI 的，跟 ComfyUI 的 aiohttp 不能混用，
所以这里按规范手写——好在需要的部分很小：五个方法、一个会话头、标准错误码。

响应统一回 ``application/json``。规范要求客户端同时接受 JSON 和 SSE，
所以不返回 SSE 是合法的；代价是拿不到流式进度，但工具调用本身会等结果再返回。
"""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import mimetypes
import os
import time
import uuid
from typing import Any, Dict, List, Optional

from aiohttp import web

from . import routes
from . import tool_impl
from .graph_convert import ConversionError
from .ports import PortError, scan_workflow
from .tool_specs import BUILTIN_SPECS

logger = logging.getLogger("comfyui_mcp_bridge.http_mcp")

SERVER_NAME = "comfyui-mcp-bridge"
PROTOCOL_VERSIONS = ("2025-06-18", "2025-03-26", "2024-11-05")
SESSION_HEADER = "Mcp-Session-Id"

# 小文件内联回模型看，大文件给 URL（只有一个端口时也别把响应塞成几十兆）
INLINE_MAX_BYTES = int(os.environ.get("COMFY_MCP_HTTP_INLINE_MAX", 1024 * 1024))
INLINE_MAX_COUNT = int(os.environ.get("COMFY_MCP_HTTP_INLINE_COUNT", 4))


# ---------------------------------------------------------------- 错误码

PARSE_ERROR = -32700
INVALID_REQUEST = -32600
METHOD_NOT_FOUND = -32601
INVALID_PARAMS = -32602
INTERNAL_ERROR = -32603


class RpcError(Exception):
    def __init__(self, code: int, message: str):
        super().__init__(message)
        self.code = code


# ---------------------------------------------------------------- 会话

class _Sessions:
    """最简会话：只记协议版本和最后活动时间，不做鉴权（同端口本来就没鉴权）。"""

    def __init__(self) -> None:
        self._data: Dict[str, Dict[str, Any]] = {}

    def create(self, version: str) -> str:
        sid = uuid.uuid4().hex
        self._data[sid] = {"version": version, "created": time.time()}
        return sid

    def get(self, sid: Optional[str]) -> Optional[Dict[str, Any]]:
        return self._data.get(sid or "")

    def drop(self, sid: Optional[str]) -> bool:
        return bool(self._data.pop(sid or "", None))

    def __len__(self) -> int:
        return len(self._data)


SESSIONS = _Sessions()


# ---------------------------------------------------------------- 工具清单

def _workflow_index() -> Dict[str, Dict[str, Any]]:
    """工具名 → {workflow, description, input_schema, output_kind}。

    列表和调用共用这一份：否则会出现「列出来了但调不动」——
    这个 bug 真的发生过一次（tools/list 有 18 个，tools/call 只认 17 个）。
    """
    index: Dict[str, Dict[str, Any]] = {}
    try:
        object_info = routes.get_object_info()
    except Exception as exc:  # noqa: BLE001
        logger.warning("[MCP-HTTP] 拿不到 object_info，工作流工具为空: %s", exc)
        return index

    for name, path in routes._iter_workflow_files():
        try:
            workflow = routes._load_json_file(path)
            spec = scan_workflow(
                workflow,
                object_info=object_info,
                fallback_tool_name=os.path.splitext(os.path.basename(name))[0],
            )
        except (ConversionError, PortError, json.JSONDecodeError, OSError) as exc:
            logger.debug("[MCP-HTTP] 跳过 %s: %s", name, exc)
            continue
        if not spec.enabled:
            continue
        if any("没有 MCPWorkflowInput" in w for w in spec.warnings):
            continue
        data = spec.to_dict()

        description = (data.get("description") or "").strip() or (
            f"运行 ComfyUI 工作流 '{os.path.splitext(name)[0]}'。"
            "（该工作流的入口节点没填说明，建议补上，模型才知道什么时候该用它。）"
        )
        description += (
            f"\n产出类型: {data.get('output_kind', 'auto')}。"
            "单端口形态不推进度，超过一分钟的生成建议 wait=false 拿 prompt_id，"
            "再用 comfy_wait 续等；否则可能撞客户端自己的工具超时。"
        )

        # HTTP 形态补两个非端口参数：能不能等、等多久。
        # 不加的话模型没有手段把长任务改成「先拿 id 再续等」。
        schema = dict(data.get("input_schema") or {"type": "object", "properties": {}})
        props = dict(schema.get("properties") or {})
        props["wait"] = {
            "type": "boolean",
            "default": True,
            "description": "false 则提交完立刻返回 prompt_id，不等出结果。",
        }
        props["timeout"] = {
            "type": "number",
            "description": f"等待上限（秒）。默认 {tool_impl.DEFAULT_TIMEOUT:.0f}。",
        }
        schema["properties"] = props
        schema.pop("additionalProperties", None)

        index[data["tool_name"]] = {
            "workflow": name,
            "description": description,
            "input_schema": schema,
        }
    return index


def _workflow_tools() -> List[Dict[str, Any]]:
    """把带 MCPWorkflowInput 的工作流变成工具。schema 用 ports 里现成的那份。"""
    return [
        {
            "name": tool_name,
            "description": item["description"],
            "inputSchema": item["input_schema"],
        }
        for tool_name, item in _workflow_index().items()
    ]


def tool_list() -> List[Dict[str, Any]]:
    builtin = [
        {"name": s["name"], "description": s["description"], "inputSchema": s["inputSchema"]}
        for s in BUILTIN_SPECS
    ]
    return builtin + _workflow_tools()


# ---------------------------------------------------------------- content 组装

def _origin(request: web.Request) -> str:
    forwarded = request.headers.get("X-Forwarded-Proto")
    scheme = forwarded or request.scheme or "http"
    return f"{scheme}://{request.host}"


def _build_content(result: tool_impl.ToolResult, request: web.Request) -> List[Dict[str, Any]]:
    content: List[Dict[str, Any]] = [{"type": "text", "text": result.text}]
    if not result.outputs:
        return content

    origin = _origin(request)
    inlined = 0
    for item in result.outputs:
        url = item.get("url") or ""
        absolute = origin + url if url.startswith("/") else (origin + "/" + url if url else "")
        kind = item.get("kind")
        raw = tool_impl._read_output(item)

        can_inline = (
            raw is not None
            and kind in ("image", "audio")
            and len(raw) <= INLINE_MAX_BYTES
            and inlined < INLINE_MAX_COUNT
        )
        if can_inline:
            mime = (
                mimetypes.guess_type(item.get("filename") or "")[0]
                or ("image/png" if kind == "image" else "audio/wav")
            )
            content.append(
                {
                    "type": kind,
                    "data": base64.b64encode(raw).decode("ascii"),
                    "mimeType": mime,
                }
            )
            inlined += 1
            continue

        # 视频这类大文件不内联：同一端口上给个地址，客户端自己去拉
        size = f"{len(raw) / 1024 / 1024:.1f} MB" if raw else "未知大小"
        content.append(
            {
                "type": "text",
                "text": f"{kind or 'file'}：{absolute}（{size}，超过内联上限，按需下载）",
            }
        )
    return content


# ---------------------------------------------------------------- 方法分发


async def _initialize(params: Dict[str, Any], request: web.Request) -> Dict[str, Any]:
    requested = str(params.get("protocolVersion") or "")
    version = requested if requested in PROTOCOL_VERSIONS else PROTOCOL_VERSIONS[0]
    return {
        "protocolVersion": version,
        "capabilities": {"tools": {"listChanged": False}},
        "serverInfo": {"name": SERVER_NAME, "version": routes.BRIDGE_VERSION},
        "instructions": (
            "这个端点直接把 ComfyUI 的生成能力暴露成工具。"
            "现成工作流会作为独立工具出现（如 minimax_h3_ref2v）；"
            "也可以用 comfy_node_catalog + comfy_validate_graph + comfy_run_graph 自己连图。"
            "模型文件名必须先 comfy_list_models 查，不能猜。"
        ),
    }


async def _call_tool(params: Dict[str, Any], request: web.Request) -> Dict[str, Any]:
    name = params.get("name")
    if not name:
        raise RpcError(INVALID_PARAMS, "tools/call 缺少 name")
    args = params.get("arguments") or {}
    if not isinstance(args, dict):
        raise RpcError(INVALID_PARAMS, "arguments 必须是对象")
    name = str(name)

    # 工作流工具（如 minimax_h3_ref2v）不是一个独立的 handler，它就是
    # comfy_run_workflow + 固定的 workflow 名。所以这里先查内置，查不到再当工作流工具。
    if name not in tool_impl.DISPATCH:
        index = _workflow_index()
        hit = index.get(name)
        if hit is None:
            available = "、".join(sorted(index)) or "（当前没有登记合格工作流）"
            return {
                "content": [{
                    "type": "text",
                    "text": (
                        f"❌ 没有这个工具：{name}\n"
                        f"内置工具见 tools/list（17 个，都以 comfy_ 开头）；"
                        f"工作流工具目前有：{available}"
                    ),
                }],
                "isError": True,
            }
        # 端口参数要装进 inputs：run_workflow 只认 {"workflow", "inputs", "wait", "timeout"}
        forwarded: Dict[str, Any] = {
            "workflow": hit["workflow"],
            "inputs": {k: v for k, v in args.items() if k not in ("wait", "timeout", "overrides")},
        }
        forwarded["wait"] = args.get("wait", True) is not False
        if args.get("timeout") is not None:
            forwarded["timeout"] = args["timeout"]
        if args.get("overrides"):
            forwarded["overrides"] = args["overrides"]
        try:
            result = await tool_impl.run_workflow(forwarded)
        except tool_impl.ToolError as exc:
            return {"content": [{"type": "text", "text": f"❌ {exc}"}], "isError": True}
        except (ConversionError, PortError) as exc:
            return {"content": [{"type": "text", "text": f"❌ {exc}"}], "isError": True}
        except Exception as exc:  # noqa: BLE001
            logger.exception("[MCP-HTTP] 工作流工具 %s 崩了", name)
            return {
                "content": [{
                    "type": "text",
                    "text": f"❌ {name} 执行出错：{type(exc).__name__}: {exc}",
                }],
                "isError": True,
            }
        return {"content": _build_content(result, request), "isError": result.is_error}

    try:
        result = await tool_impl.call_tool(name, args)
    except tool_impl.ToolError as exc:
        return {"content": [{"type": "text", "text": f"❌ {exc}"}], "isError": True}
    except (ConversionError, PortError) as exc:
        return {"content": [{"type": "text", "text": f"❌ {exc}"}], "isError": True}
    except Exception as exc:  # noqa: BLE001
        logger.exception("[MCP-HTTP] 工具 %s 崩了", name)
        return {
            "content": [{"type": "text", "text": f"❌ {name} 内部错误：{type(exc).__name__}: {exc}"}],
            "isError": True,
        }

    return {"content": _build_content(result, request), "isError": result.is_error}


async def _dispatch_method(
    method: str, params: Dict[str, Any], request: web.Request
) -> Dict[str, Any]:
    if method == "initialize":
        return await _initialize(params, request)
    if method == "ping":
        return {}
    if method == "tools/list":
        return {"tools": tool_list()}
    if method == "tools/call":
        return await _call_tool(params, request)
    # 客户端常会顺手问这些，回空列表比报错友好
    if method in ("resources/list", "prompts/list", "resources/templates/list"):
        key = method.split("/")[0]
        return {key: []}
    raise RpcError(METHOD_NOT_FOUND, f"不支持的方法：{method}")


async def _handle_message(
    message: Any, request: web.Request
) -> Optional[Dict[str, Any]]:
    """处理一条 JSON-RPC 消息。任何校验失败都要变成 error 响应，不能冒泡成 500。"""
    msg_id = message.get("id") if isinstance(message, dict) else None
    try:
        if not isinstance(message, dict):
            raise RpcError(INVALID_REQUEST, "消息必须是 JSON 对象")
        if message.get("jsonrpc") != "2.0":
            raise RpcError(INVALID_REQUEST, "jsonrpc 必须是 '2.0'")

        method = message.get("method")
        if not method:
            # 可能是客户端发来的 response（我们没发过请求，忽略）
            return None
        if msg_id is None:
            # 通知：不需要回复。initialized / cancelled 都落这里。
            return None

        result = await _dispatch_method(str(method), message.get("params") or {}, request)
        return {"jsonrpc": "2.0", "id": msg_id, "result": result}
    except RpcError as exc:
        if msg_id is None:
            return None  # 通知出错也不回包，否则客户端会当成意外消息
        return {
            "jsonrpc": "2.0",
            "id": msg_id,
            "error": {"code": exc.code, "message": str(exc)},
        }
    except Exception as exc:  # noqa: BLE001
        logger.exception("[MCP-HTTP] 处理消息时崩了")
        if msg_id is None:
            return None
        return {
            "jsonrpc": "2.0",
            "id": msg_id,
            "error": {"code": INTERNAL_ERROR, "message": f"{type(exc).__name__}: {exc}"},
        }


# ---------------------------------------------------------------- HTTP 入口


async def handle_post(request: web.Request) -> web.StreamResponse:
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001
        return web.json_response(
            {"jsonrpc": "2.0", "id": None,
             "error": {"code": PARSE_ERROR, "message": "请求体不是合法 JSON"}},
            status=400,
        )

    batch = isinstance(body, list)
    messages = body if batch else [body]
    if batch and not messages:
        return web.json_response(
            {"jsonrpc": "2.0", "id": None,
             "error": {"code": INVALID_REQUEST, "message": "空 batch"}},
            status=400,
        )

    results = await asyncio.gather(
        *[_handle_message(m, request) for m in messages], return_exceptions=False
    )
    replies = [r for r in results if r is not None]

    session_id = request.headers.get(SESSION_HEADER)
    if not session_id:
        version = PROTOCOL_VERSIONS[0]
        for m in messages:
            if isinstance(m, dict) and m.get("method") == "initialize":
                requested = str((m.get("params") or {}).get("protocolVersion") or "")
                version = requested if requested in PROTOCOL_VERSIONS else version
                break
        session_id = SESSIONS.create(version)

    if not replies:
        # 全是通知：规范要求 202 且无 body
        resp = web.Response(status=202)
        resp.headers[SESSION_HEADER] = session_id
        return resp

    payload: Any = replies[0] if not batch else replies
    resp = web.json_response(payload)
    resp.headers[SESSION_HEADER] = session_id
    return resp


async def handle_get(request: web.Request) -> web.Response:
    """规范里 GET 用来开 SSE 流。我们不推流，就如实说明能力。"""
    return web.json_response(
        {
            "name": SERVER_NAME,
            "version": routes.BRIDGE_VERSION,
            "protocolVersion": PROTOCOL_VERSIONS[0],
            "transport": "streamable-http",
            "note": (
                "POST /mcp 处理 JSON-RPC，响应为 application/json。"
                "本端点不提供 SSE 流，所以没有服务器主动推送的通知；"
                "进度请用 comfy_run_graph(wait=false) + 轮询 comfy_result 获取。"
            ),
            "sessions": len(SESSIONS),
            "tools": len(tool_list()),
        }
    )


async def handle_delete(request: web.Request) -> web.Response:
    dropped = SESSIONS.drop(request.headers.get(SESSION_HEADER))
    return web.json_response({"ok": True, "closed": dropped}, status=200)


def register(routes_table: web.RouteTableDef) -> None:
    """挂到 ComfyUI 的 aiohttp 路由表上。"""
    routes_table.post("/mcp")(handle_post)
    routes_table.get("/mcp")(handle_get)
    routes_table.delete("/mcp")(handle_delete)
    logger.info("[MCP Bridge] MCP 端点已挂载：POST/GET/DELETE /mcp（JSON-RPC over HTTP）")
