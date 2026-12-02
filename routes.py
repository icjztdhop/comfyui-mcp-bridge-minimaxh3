"""在 ComfyUI 里注册 ``/mcp/*`` 控制面路由。

职责分工（故意划得很清楚）：

* **控制面（本文件）** 只做"纯函数"的事：工作流发现、端口扫描、参数注入、
  把 UI 图编译成 API prompt。这些逻辑不碰 ComfyUI 的执行内部，跨版本稳定。
* **执行** 走 ComfyUI 自己的标准 ``POST /prompt`` / ``GET /history`` / ``GET /view``。
  MCP 服务器直接调这些官方接口，不依赖本插件的内部实现。

额外提供一个 ``POST /mcp/run`` 便捷接口（编译+入队一步到位），方便 curl 直接测；
它内部用到了 ComfyUI 的排队内部结构，因此做了签名自适应和降级处理。
"""

from __future__ import annotations

import asyncio
import inspect
import io
import json
import logging
import os
import time
import uuid
from typing import Any, Dict, List, Optional, Tuple

from aiohttp import web

from . import media
from .graph_convert import ConversionError, build_object_info
from .ports import (
    MANIFEST_NODE,
    PortError,
    WorkflowSpec,
    _sanitize_tool_name,
    apply_inputs,
    scan_workflow,
    unwrap_workflow,
)

logger = logging.getLogger("comfyui_mcp_bridge")

BRIDGE_VERSION = "1.0.0"
API_PREFIX = "/mcp"

_OBJECT_INFO_CACHE: Dict[str, Any] = {}
_OBJECT_INFO_TS = 0.0
_OBJECT_INFO_TTL = 30.0


# --------------------------------------------------------------------- helpers


def get_object_info() -> Dict[str, Any]:
    """带缓存的 object_info（自定义节点热重载后会过期刷新）。"""
    global _OBJECT_INFO_CACHE, _OBJECT_INFO_TS
    now = time.time()
    if not _OBJECT_INFO_CACHE or now - _OBJECT_INFO_TS > _OBJECT_INFO_TTL:
        _OBJECT_INFO_CACHE = build_object_info()
        _OBJECT_INFO_TS = now
    return _OBJECT_INFO_CACHE


# ------------------------------------------------------------ 进度旁路捕获
#
# ComfyUI 在采样循环里发 `progress`（value/max/node/prompt_id）和
# `executing`（当前节点）两种 websocket 事件（main.py:499 / execution.py:496）。
# 插件就在进程内，包一层 PromptServer.send_sync 就能旁路拿到，不用让 MCP 侧
# 去连 websocket（那样还得加依赖）。patch 失败就降级，不影响任何功能。

_PROGRESS: Dict[str, Dict[str, Any]] = {}
_PROGRESS_EVENTS = 40
_PROGRESS_KEEP = 32


def _record_progress(event: str, data: Any) -> None:
    if not isinstance(data, dict):
        return
    prompt_id = data.get("prompt_id")
    if not prompt_id:
        return
    slot = _PROGRESS.setdefault(str(prompt_id), {"events": []})
    slot["updated"] = time.time()

    if event == "executing":
        node = data.get("node")
        slot["node"] = node
        if node is None:
            slot["finished"] = True
        slot["events"].append({"t": round(slot["updated"] % 100000, 2), "node": node})
    elif event == "progress":
        slot["node"] = data.get("node")
        slot["value"] = data.get("value")
        slot["max"] = data.get("max")
        slot["events"].append(
            {
                "t": round(slot["updated"] % 100000, 2),
                "node": data.get("node"),
                "value": data.get("value"),
                "max": data.get("max"),
            }
        )
    else:
        return

    if len(slot["events"]) > _PROGRESS_EVENTS:
        del slot["events"][: len(slot["events"]) - _PROGRESS_EVENTS]
    if len(_PROGRESS) > _PROGRESS_KEEP:
        for stale in sorted(_PROGRESS, key=lambda key: _PROGRESS[key].get("updated", 0))[
            : len(_PROGRESS) - _PROGRESS_KEEP
        ]:
            _PROGRESS.pop(stale, None)


def install_progress_spy() -> bool:
    """包一层 send_sync 捕获进度事件。返回是否成功（失败只是没进度，不影响功能）。"""
    try:
        from server import PromptServer  # type: ignore

        instance = getattr(PromptServer, "instance", None)
        if instance is None:
            return False
        original = getattr(instance, "send_sync", None)
        if original is None or getattr(original, "_mcp_spy", False):
            return bool(original)

        def send_sync(event, data, sid=None):  # noqa: ANN001
            try:
                _record_progress(event, data)
            except Exception:  # noqa: BLE001 - 记录进度绝不能拖累主流程
                pass
            return original(event, data, sid)

        send_sync._mcp_spy = True  # type: ignore[attr-defined]
        instance.send_sync = send_sync  # type: ignore[assignment]
        logger.info("[MCP Bridge] 已挂上进度旁路捕获")
        return True
    except Exception as exc:  # noqa: BLE001
        logger.debug("[MCP Bridge] 进度捕获不可用（不影响功能）: %s", exc)
        return False


def progress_snapshot(prompt_id: str) -> Dict[str, Any]:
    slot = _PROGRESS.get(str(prompt_id)) or {}
    return {
        "prompt_id": prompt_id,
        "known": bool(slot),
        "node": slot.get("node"),
        "value": slot.get("value"),
        "max": slot.get("max"),
        "finished": slot.get("finished", False),
        "events": slot.get("events") or [],
    }


def _ok(payload: Dict[str, Any], status: int = 200) -> web.Response:
    return web.json_response({"ok": True, **payload}, status=status)


def _err(message: str, status: int = 400, **extra: Any) -> web.Response:
    logger.warning("[MCP] %s", message)
    return web.json_response(
        {"ok": False, "error": message, **extra}, status=status
    )


def workflow_dirs() -> List[str]:
    """工作流搜索路径。

    1. 环境变量 ``COMFY_MCP_WORKFLOW_DIR``（可用 os.pathsep 分隔多个）
    2. 插件自带的 ``mcp_workflows/``
    3. 兼容旧版误扫的兜底位置 ``<custom_nodes>/mcp_workflows/``
    4. ComfyUI 界面保存工作流的默认位置 ``user/default/workflows/``
    """
    dirs: List[str] = []

    env = os.environ.get("COMFY_MCP_WORKFLOW_DIR")
    if env:
        dirs.extend(part for part in env.split(os.pathsep) if part.strip())

    here = os.path.dirname(os.path.abspath(__file__))  # .../comfyui_mcp_bridge
    plugin_parent = os.path.dirname(here)              # .../custom_nodes
    # 正确位置：插件自带的工作流目录
    dirs.append(os.path.join(here, "mcp_workflows"))
    # 兼容旧版本误扫的兜底位置（custom_nodes/mcp_workflows）
    dirs.append(os.path.join(plugin_parent, "mcp_workflows"))

    try:
        import folder_paths  # type: ignore

        base = getattr(folder_paths, "base_path", None) or os.getcwd()
        user_dir = getattr(folder_paths, "user_directory", None) or os.path.join(
            base, "user"
        )
        dirs.append(os.path.join(user_dir, "default", "workflows"))
    except Exception:
        pass

    seen = set()
    result = []
    for directory in dirs:
        normalized = os.path.normpath(directory)
        if normalized not in seen:
            seen.add(normalized)
            result.append(normalized)
    return result


def writable_workflow_dir() -> str:
    """动态注册的工作流写到哪里。"""
    target = workflow_dirs()[0] if os.environ.get("COMFY_MCP_WORKFLOW_DIR") else None
    if not target:
        plugin_dir = os.path.dirname(os.path.abspath(__file__))
        target = os.path.join(plugin_dir, "mcp_workflows")
    os.makedirs(target, exist_ok=True)
    return target


def _iter_workflow_files() -> List[Tuple[str, str]]:
    """返回 ``[(标识名, 绝对路径), ...]``。"""
    found: List[Tuple[str, str]] = []
    seen_names = set()
    for directory in workflow_dirs():
        if not os.path.isdir(directory):
            continue
        for root, _dirs, files in os.walk(directory):
            for filename in sorted(files):
                if not filename.lower().endswith(".json"):
                    continue
                path = os.path.join(root, filename)
                rel = os.path.relpath(path, directory).replace(os.sep, "/")
                name = rel[:-5]  # 去掉 .json
                if name in seen_names:
                    continue
                seen_names.add(name)
                found.append((name, path))
    return found


def _load_json_file(path: str) -> Any:
    with io.open(path, encoding="utf-8") as handle:
        return json.load(handle)


def _peek_tool_name(workflow: Any) -> str:
    """廉价地读出工作流里 ``MCPWorkflowInput`` 声明的工具名。

    只翻 JSON 找那一个节点、不扫全图、不要 ``object_info``，所以可以放心
    在一堆候选文件上逐个试。找不到（或没有清单节点）就返回空串。

    存在意义：工具名（``minimax_h3_ref2v``）和工作流文件名（``MiniMax_H3_mcp``）
    本来就是两回事，用户从 ``tools/list`` 里抄到的是前者。按名字回填时如果只认
    文件名，就会得到一个「明明列出来了却说找不到」的 404。
    """
    if not isinstance(workflow, dict):
        return ""
    try:
        raw = unwrap_workflow(workflow)
    except Exception:  # noqa: BLE001 - 结构不认识就当作没工具名
        return ""
    if not isinstance(raw, dict):
        return ""

    # UI 格式：nodes[].widgets_values（list 位置化 / dict 命名式）
    for node in raw.get("nodes") or []:
        if not isinstance(node, dict) or node.get("type") != MANIFEST_NODE:
            continue
        widgets = node.get("widgets_values")
        if isinstance(widgets, list) and widgets and isinstance(widgets[0], str):
            return _sanitize_tool_name(widgets[0])
        if isinstance(widgets, dict):
            for key in ("tool_name", "name"):
                if isinstance(widgets.get(key), str):
                    return _sanitize_tool_name(widgets[key])
        inputs = node.get("inputs") or {}
        if isinstance(inputs, dict) and isinstance(inputs.get("tool_name"), str):
            return _sanitize_tool_name(inputs["tool_name"])

    # API 格式：{node_id: {class_type, inputs}}
    for node in raw.values():
        if not isinstance(node, dict) or node.get("class_type") != MANIFEST_NODE:
            continue
        inputs = node.get("inputs") or {}
        if isinstance(inputs, dict) and isinstance(inputs.get("tool_name"), str):
            return _sanitize_tool_name(inputs["tool_name"])
    return ""


def resolve_workflow(reference: Any) -> Tuple[Dict[str, Any], str]:
    """把 workflow 参数解析成 ``(工作流字典, 名称)``。

    ``reference`` 可以是：工作流名 / **工具名** / 文件路径 / 内联 JSON / 内联 dict。
    工具名和文件名通常不一样（``minimax_h3_ref2v`` vs ``MiniMax_H3_mcp``），
    两个都认，省得用户对着 ``tools/list`` 里的名字 404。
    """
    if isinstance(reference, dict):
        return reference, "inline"

    if not isinstance(reference, str) or not reference.strip():
        raise PortError("必须提供 workflow（名称、路径或内联 JSON）")

    text = reference.strip()

    # 内联 JSON
    if text.startswith("{"):
        try:
            return json.loads(text), "inline"
        except json.JSONDecodeError as exc:
            raise PortError(f"内联工作流 JSON 解析失败: {exc}") from exc

    # 已注册的名字（文件名 / 文件名去掉目录）
    candidate = text[:-5] if text.lower().endswith(".json") else text
    for name, path in _iter_workflow_files():
        if name == candidate or os.path.basename(name) == candidate:
            return _load_json_file(path), name

    # 工具名
    for name, path in _iter_workflow_files():
        try:
            workflow = _load_json_file(path)
        except Exception:  # noqa: BLE001 - 坏文件不该挡住别的候选
            continue
        if _peek_tool_name(workflow) == candidate:
            return workflow, name

    # 直接给的文件路径
    if os.path.isfile(text):
        return _load_json_file(text), os.path.splitext(os.path.basename(text))[0]

    entries = []
    for name, path in _iter_workflow_files():
        try:
            tool_name = _peek_tool_name(_load_json_file(path))
        except Exception:  # noqa: BLE001
            tool_name = ""
        entries.append(f"{name}（工具名 {tool_name}）" if tool_name else name)
    raise PortError(
        f"找不到工作流 '{text}'。已注册: {entries or '（空）'}。"
        f"搜索路径: {workflow_dirs()}"
    )


def build_spec(reference: Any) -> Tuple[WorkflowSpec, str]:
    workflow, name = resolve_workflow(reference)
    spec = scan_workflow(
        workflow,
        object_info=get_object_info(),
        fallback_tool_name=os.path.basename(name) or "workflow",
    )
    return spec, name


async def _read_json(request: web.Request) -> Dict[str, Any]:
    try:
        data = await request.json()
    except Exception as exc:  # noqa: BLE001
        raise PortError(f"请求体不是合法 JSON: {exc}") from exc
    if not isinstance(data, dict):
        raise PortError("请求体必须是 JSON 对象")
    return data


# ---------------------------------------------------------------- registration


def register(routes: web.RouteTableDef) -> None:
    """把所有 /mcp 路由挂到给定的 RouteTableDef 上。"""

    # 进度是"锦上添花"：捕获不到就只报等待秒数，不影响任何功能
    install_progress_spy()

    @routes.get(f"{API_PREFIX}/ping")
    async def mcp_ping(_request: web.Request) -> web.Response:
        return _ok({"pong": True, "version": BRIDGE_VERSION})

    @routes.get(f"{API_PREFIX}/info")
    async def mcp_info(_request: web.Request) -> web.Response:
        from .ports import MANIFEST_NODE, PORT_NODES

        return _ok(
            {
                "version": BRIDGE_VERSION,
                "port_nodes": {
                    node: {"input": inp, "kind": kind}
                    for node, (inp, kind) in PORT_NODES.items()
                },
                "manifest_node": MANIFEST_NODE,
                "workflow_dirs": workflow_dirs(),
                "writable_workflow_dir": writable_workflow_dir(),
                "capabilities": [
                    "compile",
                    "run",
                    "upload",
                    "register-workflow",
                    "ui-to-api",
                    "dotted-dynamic-inputs",
                    "prune-optional-ports",
                    "progress",
                ],
            }
        )

    # ------------------------------------------------ 动态编排：进度

    @routes.get(f"{API_PREFIX}/progress/{{prompt_id}}")
    async def mcp_progress(request: web.Request) -> web.Response:
        return _ok({"progress": progress_snapshot(request.match_info["prompt_id"])})

    @routes.get(f"{API_PREFIX}/workflows")
    async def mcp_list_workflows(request: web.Request) -> web.Response:
        include_all = request.rel_url.query.get("all") in ("1", "true", "yes")
        items: List[Dict[str, Any]] = []
        problems: List[Dict[str, str]] = []

        for name, path in _iter_workflow_files():
            try:
                workflow = _load_json_file(path)
                spec = scan_workflow(
                    workflow,
                    object_info=get_object_info(),
                    fallback_tool_name=os.path.basename(name),
                )
            except (ConversionError, PortError, json.JSONDecodeError, OSError) as exc:
                problems.append({"workflow": name, "error": str(exc)})
                continue

            has_manifest = not any(
                "没有 MCPWorkflowInput" in warning for warning in spec.warnings
            )
            if not include_all and (not has_manifest or not spec.enabled):
                continue

            entry = spec.to_dict()
            entry["workflow"] = name
            entry["path"] = path
            entry["has_manifest"] = has_manifest
            items.append(entry)

        return _ok({"workflows": items, "problems": problems})

    @routes.get(API_PREFIX + "/workflows/{name:.*}")
    async def mcp_describe_workflow(request: web.Request) -> web.Response:
        name = request.match_info["name"]
        try:
            spec, resolved = build_spec(name)
        except (ConversionError, PortError) as exc:
            return _err(str(exc), status=404)
        include_prompt = request.rel_url.query.get("prompt") in ("1", "true", "yes")
        payload = spec.to_dict(include_prompt=include_prompt)
        payload["workflow"] = resolved
        return _ok(payload)

    @routes.post(f"{API_PREFIX}/workflows")
    async def mcp_register_workflow(request: web.Request) -> web.Response:
        """动态注册一整张工作流（这就是"网络传入工作流"的入口）。"""
        try:
            body = await _read_json(request)
        except PortError as exc:
            return _err(str(exc))

        workflow = body.get("workflow") or body.get("workflow_json")
        if isinstance(workflow, str):
            try:
                workflow = json.loads(workflow)
            except json.JSONDecodeError as exc:
                return _err(f"workflow 不是合法 JSON: {exc}")
        if not isinstance(workflow, dict):
            return _err("workflow 必须是工作流 JSON 对象或其字符串形式")

        try:
            spec = scan_workflow(workflow, object_info=get_object_info())
        except (ConversionError, PortError) as exc:
            return _err(f"工作流校验失败: {exc}")

        name = body.get("name") or spec.tool_name
        safe_name = "".join(
            char if (char.isalnum() or char in "._-") else "_" for char in str(name)
        ).strip("._-") or "workflow"

        target_dir = writable_workflow_dir()
        path = os.path.join(target_dir, f"{safe_name}.json")
        if os.path.exists(path) and not body.get("overwrite", False):
            return _err(
                f"工作流 '{safe_name}' 已存在，要替换请传 overwrite=true",
                status=409,
            )
        with io.open(path, "w", encoding="utf-8") as handle:
            json.dump(workflow, handle, ensure_ascii=False, indent=1)

        payload = spec.to_dict()
        payload["workflow"] = safe_name
        payload["path"] = path
        return _ok(payload, status=201)

    @routes.delete(API_PREFIX + "/workflows/{name:.*}")
    async def mcp_delete_workflow(request: web.Request) -> web.Response:
        name = request.match_info["name"]
        target_dir = writable_workflow_dir()
        for candidate_name, path in _iter_workflow_files():
            if candidate_name != name:
                continue
            if os.path.normpath(path).startswith(os.path.normpath(target_dir)):
                os.remove(path)
                return _ok({"deleted": name})
            return _err(
                f"'{name}' 不在可写目录里，出于安全考虑不允许删除（路径: {path}）",
                status=403,
            )
        return _err(f"找不到工作流 '{name}'", status=404)

    @routes.post(f"{API_PREFIX}/compile")
    async def mcp_compile(request: web.Request) -> web.Response:
        """编译：工作流 + 参数 -> 可直接 POST 给 /prompt 的 API prompt。"""
        try:
            body = await _read_json(request)
            spec, resolved = build_spec(body.get("workflow"))
            prompt, notes = apply_inputs(
                spec,
                values=body.get("inputs") or {},
                overrides=body.get("overrides") or {},
                strict=bool(body.get("strict", True)),
                prune_optional=bool(body.get("prune_optional", True)),
            )
        except (ConversionError, PortError) as exc:
            return _err(str(exc))

        return _ok(
            {
                "workflow": resolved,
                "tool_name": spec.tool_name,
                "prompt": prompt,
                "notes": notes,
                "warnings": spec.warnings,
                "output_kind": spec.output_kind,
            }
        )

    @routes.post(f"{API_PREFIX}/upload")
    async def mcp_upload(request: web.Request) -> web.Response:
        """把 base64 / URL 图片存进 ComfyUI input 目录，返回可直接用的文件名。"""
        try:
            body = await _read_json(request)
        except PortError as exc:
            return _err(str(exc))

        source = body.get("source") or body.get("data")
        if not source:
            return _err("需要提供 source（data URI / base64 / http(s) URL）")

        try:
            data, kind = await asyncio.get_running_loop().run_in_executor(
                None, media.fetch_bytes, str(source)
            )
            rel, abs_path = media.save_to_input_dir(
                data,
                body.get("filename") or "upload.png",
                body.get("subfolder") or "mcp_inputs",
            )
        except media.MediaError as exc:
            return _err(str(exc))

        return _ok(
            {
                "name": rel,
                "path": abs_path,
                "size": len(data),
                "origin": kind,
            }
        )

    @routes.get(f"{API_PREFIX}/input-images")
    async def mcp_input_images(request: web.Request) -> web.Response:
        """列出 input 目录里已有的图片，方便复用之前上传过的素材。"""
        prefix = request.rel_url.query.get("prefix", "")
        images = media.list_input_images()
        if prefix:
            images = [name for name in images if name.startswith(prefix)]
        limit = int(request.rel_url.query.get("limit") or 500)
        return _ok({"images": images[:limit], "total": len(images)})

    @routes.post(f"{API_PREFIX}/run")
    async def mcp_run(request: web.Request) -> web.Response:
        """便捷接口：编译 + 入队（可选等待完成）。

        MCP 服务器默认不走这里（它用 /mcp/compile + 官方 /prompt），
        这个接口主要方便 curl / 脚本一把梭。
        """
        try:
            body = await _read_json(request)
            spec, resolved = build_spec(body.get("workflow"))
            prompt, notes = apply_inputs(
                spec,
                values=body.get("inputs") or {},
                overrides=body.get("overrides") or {},
                strict=bool(body.get("strict", True)),
                prune_optional=bool(body.get("prune_optional", True)),
            )
        except (ConversionError, PortError) as exc:
            return _err(str(exc))

        client_id = body.get("client_id") or f"mcp-{uuid.uuid4().hex[:12]}"
        try:
            prompt_id, number = await _enqueue(prompt, client_id)
        except Exception as exc:  # noqa: BLE001
            return _err(
                f"入队失败: {exc}。可改用 /mcp/compile 拿到 prompt 后自己 POST /prompt。",
                status=500,
            )

        payload: Dict[str, Any] = {
            "prompt_id": prompt_id,
            "number": number,
            "client_id": client_id,
            "workflow": resolved,
            "tool_name": spec.tool_name,
            "notes": notes,
        }

        wait = body.get("wait", True)
        if not wait:
            return _ok(payload)

        timeout = float(body.get("timeout") or 900)
        result = await _wait_for_history(prompt_id, timeout)
        if result is None:
            payload["status"] = "timeout"
            payload["error"] = f"等待 {timeout:.0f} 秒后仍未完成"
            return _ok(payload, status=202)

        payload["status"] = result.get("status", "unknown")
        payload["outputs"] = result.get("outputs", [])
        if result.get("error"):
            payload["error"] = result["error"]
        return _ok(payload)

    @routes.get(API_PREFIX + "/result/{prompt_id}")
    async def mcp_result(request: web.Request) -> web.Response:
        prompt_id = request.match_info["prompt_id"]
        entry = _history_entry(prompt_id)
        if entry is None:
            return _ok({"prompt_id": prompt_id, "status": "pending", "outputs": []})
        parsed = _parse_history_entry(entry)
        return _ok({"prompt_id": prompt_id, **parsed})


# -------------------------------------------------------------------- exec glue


async def _enqueue(prompt: Dict[str, Any], client_id: str) -> Tuple[str, int]:
    """走 ComfyUI 内部把 prompt 排进队列。

    这里**照抄官方 ``/prompt`` 的做法**，不自己发明。三个细节都是真机上撞出来的：

    1. ``validate_prompt`` 在各版本间变过三次：
       老版 ``(prompt)``、中间 ``(prompt_id, prompt)``、
       新版 ``async (prompt_id, prompt, partial_execution_list)``。
       按位置猜必然漏第三种，所以按**参数名**映射。
    2. ``partial_execution_list`` 默认必须是 ``None``，不能给 ``[]``。
       给空列表会被判成「Prompt has no outputs」——同一张图官方能跑，我们跑不了。
    3. 队列项在新版本是 **6 元组**（末尾多一个 sensitive 字典），
       老版本是 5 元组。多给了旧的解包会崩，少给了新的会崩，所以按
       ``execution.SENSITIVE_EXTRA_DATA_KEYS`` 是否存在来判断。
    """
    import execution  # type: ignore
    from server import PromptServer  # type: ignore

    server = PromptServer.instance
    prompt_id = str(uuid.uuid4())

    # 官方入队前会先应用节点替换，不做的话某些组件的参数不会生效
    try:
        server.node_replace_manager.apply_replacements(prompt)
    except Exception:  # noqa: BLE001 - 老版本没有这个管理器
        pass

    validate = execution.validate_prompt
    signature = inspect.signature(validate)
    args: List[Any] = []
    for name, param in signature.parameters.items():
        if name in ("prompt_id", "id"):
            args.append(prompt_id)
        elif name == "prompt":
            args.append(prompt)
        elif name == "partial_execution_list":
            args.append(None)
        elif param.default is inspect.Parameter.empty:
            # 不认识的必填参数：给 None，让 ComfyUI 自己的报错说话
            args.append(None)
        else:
            # 后面的都有默认值，不必再传
            break

    outcome = validate(*args)
    if inspect.isawaitable(outcome):
        outcome = await outcome

    valid, error, outputs, node_errors = (
        outcome if isinstance(outcome, (list, tuple)) else (outcome, None, [], [])
    )
    if not valid:
        raise RuntimeError(f"prompt 校验未通过: {error} node_errors={node_errors}")

    number = server.number
    server.number += 1
    extra_data = {
        "client_id": client_id,
        "create_time": int(time.time() * 1000),
    }

    if hasattr(execution, "SENSITIVE_EXTRA_DATA_KEYS"):
        item = (number, prompt_id, prompt, extra_data, outputs, {})
    else:
        item = (number, prompt_id, prompt, extra_data, outputs)
    server.prompt_queue.put(item)
    return prompt_id, number


def _history_entry(prompt_id: str) -> Optional[Dict[str, Any]]:
    try:
        from server import PromptServer  # type: ignore

        history = PromptServer.instance.prompt_queue.get_history(prompt_id=prompt_id)
    except Exception:  # noqa: BLE001
        return None
    if not history:
        return None
    return history.get(prompt_id)


MEDIA_KEYS = ("images", "gifs", "videos", "audio", "video", "files", "animated_images")


def _parse_history_entry(entry: Dict[str, Any]) -> Dict[str, Any]:
    """从 history 条目里抽出状态和产物列表。"""
    status_info = entry.get("status") or {}
    completed = status_info.get("completed")
    status_str = status_info.get("status_str") or (
        "success" if completed else "running"
    )

    error_message = None
    for message in status_info.get("messages") or []:
        if isinstance(message, (list, tuple)) and len(message) >= 2:
            event, data = message[0], message[1]
            if event == "execution_error" and isinstance(data, dict):
                error_message = (
                    f"{data.get('node_type')} ({data.get('node_id')}): "
                    f"{data.get('exception_message')}"
                )

    outputs: List[Dict[str, Any]] = []
    for node_id, node_output in (entry.get("outputs") or {}).items():
        if not isinstance(node_output, dict):
            continue
        for key, value in node_output.items():
            if not isinstance(value, list):
                continue
            for item in value:
                if not isinstance(item, dict) or "filename" not in item:
                    continue
                outputs.append(
                    {
                        "node_id": node_id,
                        "slot": key,
                        "filename": item.get("filename"),
                        "subfolder": item.get("subfolder", ""),
                        "type": item.get("type", "output"),
                        "view_url": _view_url(item),
                    }
                )

    return {
        "status": status_str,
        "completed": bool(completed),
        "error": error_message,
        "outputs": outputs,
    }


def _view_url(item: Dict[str, Any]) -> str:
    from urllib.parse import urlencode

    query = urlencode(
        {
            "filename": item.get("filename", ""),
            "subfolder": item.get("subfolder", ""),
            "type": item.get("type", "output"),
        }
    )
    return f"/view?{query}"


async def _wait_for_history(
    prompt_id: str, timeout: float, interval: float = 0.5
) -> Optional[Dict[str, Any]]:
    """轮询 history 等任务结束。

    ComfyUI 的任务执行在独立线程里，所以这里 await sleep 不会卡住事件循环。
    """
    deadline = time.time() + timeout
    while time.time() < deadline:
        entry = _history_entry(prompt_id)
        if entry is not None:
            parsed = _parse_history_entry(entry)
            if parsed["completed"] or parsed["error"]:
                return parsed
        await asyncio.sleep(interval)
    return None
