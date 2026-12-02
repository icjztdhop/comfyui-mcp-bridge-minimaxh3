"""HTTP MCP 的工具执行层。

跟 ``mcp_server.py``（stdio 版）的区别只有一处：**它在 ComfyUI 进程内**。
所以它不打自己的 HTTP，而是直接调 ``routes.py`` 里的入队 / 等结果 / 解析，
直接读 ``output/`` 下的产物，直接问 ``folder_paths`` 有哪些权重。

好处不只是快：只有一条路能通信时，任何"再开个连接问问自己"都是不必要的失败点。

工具清单与参数表来自 ``tool_specs.py``（和 stdio 版共用同一份）。
校验、模型清单、参数回显这些纯逻辑来自 ``mcp_graph.py``（同样共用）。
"""

from __future__ import annotations

import base64
import json
import logging
import mimetypes
import os
import time
import uuid
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple

from . import mcp_graph
from . import media
from . import routes
from .graph_convert import ConversionError
from .ports import PortError, apply_inputs, scan_workflow

logger = logging.getLogger("comfyui_mcp_bridge.http_mcp")

MANIFEST_NODE = "MCPWorkflowInput"
DEFAULT_TIMEOUT = 900.0


@dataclass
class ToolResult:
    """工具跑完的产物。``text`` 给人读，``outputs`` 给 http 层决定内联还是给 URL。"""

    text: str
    outputs: List[Dict[str, Any]] = field(default_factory=list)
    is_error: bool = False


class ToolError(Exception):
    """工具层面的失败（参数不对、找不到、执行报错），转成 isError 的响应。"""


# ---------------------------------------------------------------- 小工具


def _json(payload: Any) -> str:
    return json.dumps(payload, ensure_ascii=False, indent=2)


def _object_info() -> Dict[str, Any]:
    return routes.get_object_info()


def _index(force: bool = False) -> mcp_graph.NodeIndex:
    info = _object_info()
    return mcp_graph.NodeIndex(info)


def _model_folders() -> Dict[str, List[str]]:
    """插件里不需要 HTTP 问 /models，直接读 folder_paths。"""
    try:
        import folder_paths  # type: ignore
    except Exception:  # noqa: BLE001
        return {}
    out: Dict[str, List[str]] = {}
    for name in getattr(folder_paths, "folder_names_and_paths", {}):
        try:
            out[name] = list(folder_paths.get_filename_list(name))
        except Exception:  # noqa: BLE001
            out[name] = []
    return out


def _output_dir(kind: str) -> Optional[str]:
    try:
        import folder_paths  # type: ignore

        return folder_paths.get_directory_by_type(kind or "output")
    except Exception:  # noqa: BLE001
        return None


def _read_output(item: Dict[str, Any]) -> Optional[bytes]:
    """产物就在本机磁盘上，直接读——这是"进程内"最实际的收益。"""
    base = _output_dir(item.get("type") or "output")
    if not base:
        return None
    path = os.path.join(base, item.get("subfolder") or "", item.get("filename") or "")
    try:
        with open(path, "rb") as fh:
            return fh.read()
    except OSError:
        return None


def _artifact_kind(filename: str) -> str:
    ext = os.path.splitext(filename or "")[1].lower()
    if ext in {".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp"}:
        return "image"
    if ext in {".mp4", ".webm", ".mov", ".mkv"}:
        return "video"
    if ext in {".wav", ".mp3", ".flac", ".ogg"}:
        return "audio"
    return "file"


def _abs_url(relative: str, base_url: str = "") -> str:
    """把 /view?... 拼成客户端能直接打开的绝对地址。"""
    if not base_url:
        return relative
    return base_url.rstrip("/") + "/" + relative.lstrip("/")


# ---------------------------------------------------------------- 查询类


async def list_workflows(args: Dict[str, Any]) -> ToolResult:
    include_all = bool(args.get("include_all"))
    items: List[Dict[str, Any]] = []
    problems: List[str] = []
    info = _object_info()

    for name, path in routes._iter_workflow_files():
        try:
            workflow = routes._load_json_file(path)
            spec = scan_workflow(
                workflow,
                object_info=info,
                fallback_tool_name=os.path.splitext(os.path.basename(name))[0],
            )
        except (ConversionError, PortError, json.JSONDecodeError, OSError) as exc:
            problems.append(f"{name}: {exc}")
            continue
        has_manifest = not any("没有 MCPWorkflowInput" in w for w in spec.warnings)
        if not include_all and (not has_manifest or not spec.enabled):
            continue
        entry = spec.to_dict()
        entry["workflow"] = os.path.splitext(name)[0]
        entry["has_manifest"] = has_manifest
        items.append(entry)

    if not items:
        head = "这个 ComfyUI 上还没有可当工具用的工作流。"
        if problems:
            head += "\n解析失败：\n" + "\n".join(f"  · {p}" for p in problems)
        head += (
            "\n\n两条路：\n"
            "  · 在 ComfyUI 里给工作流加 MCP 工作流入口节点，保存后即可\n"
            "  · 直接调 comfy_run_graph 提交你自己连的图（不需要工作流）"
        )
        return ToolResult(head)

    lines = [f"共 {len(items)} 个工作流可当工具用："]
    for entry in items:
        ports = entry.get("ports") or []
        required = [p["name"] for p in ports if p.get("required")]
        optional = [p["name"] for p in ports if not p.get("required")]
        lines.append(f"\n· {entry['tool_name']}  ←  {entry['workflow']}")
        if entry.get("description"):
            lines.append(f"    {entry['description'].splitlines()[0]}")
        lines.append(f"    必填：{', '.join(required) or '无'}")
        if optional:
            lines.append(f"    可选：{', '.join(optional)}")
    if problems:
        lines.append("\n解析失败（修好才会出现）：")
        lines += [f"  · {p}" for p in problems]
    return ToolResult("\n".join(lines))


async def describe_workflow(args: Dict[str, Any]) -> ToolResult:
    ref = args.get("workflow")
    if not ref:
        raise ToolError("缺少 workflow 参数（工作流名或工具名）")
    spec, resolved = routes.build_spec(ref)
    data = spec.to_dict(include_prompt=bool(args.get("include_prompt")))
    data["workflow"] = resolved
    lines = [f"{spec.tool_name}（文件：{resolved}）"]
    if spec.description:
        lines.append(spec.description)
    lines.append("")
    lines.append("参数：")
    for port in data.get("ports") or []:
        flag = "必填" if port.get("required") else "可选"
        default = port.get("default")
        tail = f"，默认 {default!r}" if default is not None else ""
        lines.append(f"  · {port['name']}  ({port['kind']}, {flag}{tail})")
    for warning in data.get("warnings") or []:
        lines.append(f"⚠️ {warning}")
    return ToolResult("\n".join(lines))


async def queue_status(args: Dict[str, Any]) -> ToolResult:
    from server import PromptServer  # type: ignore

    queue = PromptServer.instance.prompt_queue
    # 不同版本的方法名不一样：这里只用 get_current_queue()，它一直返回
    # (running, pending) 两个列表。新版本另有 get_running_queue()，但旧版没有。
    try:
        running, pending = queue.get_current_queue()
    except (AttributeError, TypeError, ValueError) as exc:
        raise ToolError(f"读不到队列（ComfyUI 版本差异）：{exc}") from exc

    lines = [f"正在跑 {len(running)} 个，排队 {len(pending)} 个"]
    for label, items in (("▶", running), ("⏳", pending)):
        for item in items:
            num = item[0] if len(item) > 0 else "?"
            pid = item[1] if len(item) > 1 else "?"
            lines.append(f"  {label} #{num} {pid}")
    if not running and not pending:
        lines.append("队列空闲。")
    return ToolResult("\n".join(lines))


async def node_catalog(args: Dict[str, Any]) -> ToolResult:
    index = _index()
    page = index.catalog(
        query=str(args.get("query") or ""),
        accepts=str(args.get("accepts") or ""),
        produces=str(args.get("produces") or ""),
        category=str(args.get("category") or ""),
        limit=int(args.get("limit") or 30),
        offset=int(args.get("offset") or 0),
        include_deprecated=bool(args.get("include_deprecated")),
    )
    shown = len(page["nodes"])
    head: Dict[str, Any] = {
        "匹配总数": page["total"],
        "本页": f"{page['offset'] + 1}-{page['offset'] + shown}（共 {shown} 条）",
    }
    if page["total"] > page["offset"] + shown:
        head["翻页"] = f"用 offset={page['offset'] + shown} 看下一页"
    if not page["nodes"]:
        head["建议"] = (
            f"没匹配到。换个关键词，或用 produces/accepts 按类型找；"
            f"这个 ComfyUI 一共装了 {len(index)} 个节点。"
        )
    return ToolResult(_json({**head, "nodes": page["nodes"]}))


async def node_schema(args: Dict[str, Any]) -> ToolResult:
    name = args.get("class")
    if not name:
        raise ToolError("缺少 class 参数（节点类型名，如 KSampler）")
    index = _index()
    try:
        schema = index.schema(str(name))
    except KeyError as exc:
        raise ToolError(str(exc).strip("'\"")) from exc
    return ToolResult(_json(schema))


async def list_models(args: Dict[str, Any]) -> ToolResult:
    index = _index()
    folders = _model_folders()
    report = mcp_graph.model_inventory(
        index,
        folders or None,
        query=str(args.get("query") or ""),
        kind=str(args.get("kind") or ""),
        include_empty=bool(args.get("include_empty")),
        limit=max(1, min(int(args.get("limit") or 40), 200)),
    )
    head: Dict[str, Any] = {
        "来源": f"ComfyUI folder_paths：{len(folders)} 个目录 / "
                f"{sum(len(v) for v in folders.values())} 个文件",
    }
    models = report.get("模型") or {}
    if models:
        head["用途"] = {
            key: {
                "能填在哪": entry["inputs"][:6],
                "哪些节点在用": entry["nodes"][:6],
                "文件数": entry["files_total"],
            }
            for key, entry in models.items()
        }
    return ToolResult(_json({**head, **report}))


async def list_input_images(args: Dict[str, Any]) -> ToolResult:
    prefix = str(args.get("prefix") or "")
    limit = int(args.get("limit") or 200)
    names = [n for n in media.list_input_images() if n.startswith(prefix)]
    if not names:
        return ToolResult(f"input 目录里没有图片{'（前缀 ' + prefix + '）' if prefix else ''}。")
    shown = names[:limit]
    lines = [f"input 目录里有 {len(names)} 张图（显示前 {len(shown)} 张）："]
    lines += [f"  · {n}" for n in shown]
    if len(names) > len(shown):
        lines.append(f"  … 还有 {len(names) - len(shown)} 张")
    lines.append("\n这些名字可以直接填进图片端口，不必再上传一次。")
    return ToolResult("\n".join(lines))


# ---------------------------------------------------------------- 校验与运行


async def validate_graph(args: Dict[str, Any]) -> ToolResult:
    graph = args.get("graph")
    if not graph:
        raise ToolError("缺少 graph 参数（{节点ID: {class_type, inputs}}）")
    if isinstance(graph, str):
        try:
            graph = json.loads(graph)
        except json.JSONDecodeError as exc:
            raise ToolError(f"graph 是字符串但不是合法 JSON：{exc}") from exc
    index = _index()
    report = mcp_graph.validate_graph(graph, index, list(args.get("intentional_empty") or []))
    if not report["ok"]:
        return ToolResult(mcp_graph.format_validation(report), is_error=True)

    stats = report["stats"]
    lines = [
        f"✅ 校验通过：{stats.get('nodes')} 节点 / {stats.get('links')} 连线 / "
        f"{stats.get('classes')} 种节点，输出节点 {stats.get('output_nodes')}"
    ]
    models = stats.get("models") or {}
    if models:
        lines.append(
            "会加载的模型："
            + " · ".join(f"{kind}={path}" for kind, files in models.items() for path in files)
        )
    lines.append("调 comfy_run_graph 提交（同一个 graph 直接传过去就行）。")
    lines += [f"⚠️ {w}" for w in report["warnings"]]
    lines += [f"ℹ️ {i}" for i in report["infos"]]
    return ToolResult("\n".join(lines))


async def run_graph(args: Dict[str, Any]) -> ToolResult:
    graph = args.get("graph")
    prompt_id = str(args.get("prompt_id") or "")

    if prompt_id and not graph:
        return await _wait_existing(prompt_id, args)

    if not graph:
        raise ToolError("要么给 graph，要么给 prompt_id（续等一个已提交的图）")
    if isinstance(graph, str):
        try:
            graph = json.loads(graph)
        except json.JSONDecodeError as exc:
            raise ToolError(f"graph 是字符串但不是合法 JSON：{exc}") from exc

    intentional = list(args.get("intentional_empty") or [])
    index = _index()
    report = mcp_graph.validate_graph(graph, index, intentional)
    if not report["ok"] and not args.get("force"):
        return ToolResult(
            mcp_graph.format_validation(report)
            + "\n\n（确认就是这么设计的，可以加 force=true 跳过校验）",
            is_error=True,
        )

    nodes = mcp_graph.normalize_api_graph(graph)
    params = mcp_graph.graph_params(nodes, index)
    client_id = f"mcp-http-{uuid.uuid4().hex[:12]}"

    started = time.time()
    try:
        pid, number = await routes._enqueue(graph, client_id)
    except Exception as exc:  # noqa: BLE001
        return ToolResult(f"入队失败：{exc}", is_error=True)

    saved = ""
    if args.get("save_as") or args.get("tool_name"):
        try:
            saved = _save_graph(graph, args)
        except Exception as exc:  # noqa: BLE001
            saved = f"（存工作流失败：{exc}）"

    if args.get("wait", True) is False:
        lines = [f"已提交，prompt_id={pid}（队列号 #{number}）"]
        lines += _param_lines(params)
        lines.append(f"\n用 comfy_run_graph(prompt_id=\"{pid}\") 继续等，能拿到结果和探针。")
        if saved:
            lines.append(saved)
        return ToolResult("\n".join(lines))

    timeout = float(args.get("timeout") or DEFAULT_TIMEOUT)
    result = await routes._wait_for_history(pid, timeout)
    elapsed = time.time() - started

    if result is None:
        lines = [f"⏳ 等了 {timeout:.0f} 秒还没完成，prompt_id={pid}"]
        lines.append(f"再调一次 comfy_run_graph(prompt_id=\"{pid}\") 接着等——任务还在 GPU 上跑，别重新提交。")
        lines += _param_lines(params)
        return ToolResult("\n".join(lines))

    if result.get("error"):
        return ToolResult(
            _failure_text(pid, result, elapsed) + "\n" + "\n".join(_param_lines(params)),
            is_error=True,
        )

    return _success_result(pid, result, elapsed, params, saved)


async def run_workflow(args: Dict[str, Any]) -> ToolResult:
    ref = args.get("workflow")
    if not ref:
        raise ToolError("缺少 workflow 参数")
    spec, resolved = routes.build_spec(ref)
    try:
        prompt, notes = apply_inputs(
            spec,
            values=args.get("inputs") or {},
            overrides=args.get("overrides") or {},
        )
    except (ConversionError, PortError) as exc:
        raise ToolError(str(exc)) from exc

    client_id = f"mcp-http-{uuid.uuid4().hex[:12]}"
    started = time.time()
    try:
        pid, number = await routes._enqueue(prompt, client_id)
    except Exception as exc:  # noqa: BLE001
        return ToolResult(f"入队失败：{exc}", is_error=True)

    if args.get("wait", True) is False:
        lines = [f"已提交，prompt_id={pid}（队列号 #{number}）", f"工作流：{resolved}"]
        if notes:
            lines += [f"ℹ️ {n}" for n in notes]
        return ToolResult("\n".join(lines))

    timeout = float(args.get("timeout") or DEFAULT_TIMEOUT)
    result = await routes._wait_for_history(pid, timeout)
    elapsed = time.time() - started
    if result is None:
        return ToolResult(
            f"⏳ 等了 {timeout:.0f} 秒还没完成，prompt_id={pid}\n"
            f"用 comfy_wait(prompt_id=\"{pid}\") 接着等，别重新提交。"
        )
    if result.get("error"):
        return ToolResult(_failure_text(pid, result, elapsed), is_error=True)
    return _success_result(pid, result, elapsed, [], "", notes=notes)


async def _wait_existing(prompt_id: str, args: Dict[str, Any]) -> ToolResult:
    timeout = float(args.get("timeout") or DEFAULT_TIMEOUT)
    started = time.time()
    result = await routes._wait_for_history(prompt_id, timeout)
    elapsed = time.time() - started
    if result is None:
        progress = routes.progress_snapshot(prompt_id)
        detail = ""
        if progress.get("known"):
            detail = f"（当前节点 {progress.get('node')} {progress.get('value')}/{progress.get('max')}）"
        return ToolResult(
            f"⏳ 又等了 {timeout:.0f} 秒仍未完成{detail}，prompt_id={prompt_id}\n"
            "任务还在跑。继续用同一个 prompt_id 等，不要重新提交。"
        )
    if result.get("error"):
        return ToolResult(_failure_text(prompt_id, result, elapsed), is_error=True)
    return _success_result(prompt_id, result, elapsed, [], "")


async def result(args: Dict[str, Any]) -> ToolResult:
    prompt_id = args.get("prompt_id")
    if not prompt_id:
        raise ToolError("缺少 prompt_id")
    entry = routes._history_entry(str(prompt_id))
    if entry is None:
        progress = routes.progress_snapshot(str(prompt_id))
        if progress.get("known"):
            return ToolResult(
                f"还在跑：节点 {progress.get('node')} "
                f"{progress.get('value')}/{progress.get('max')}"
            )
        return ToolResult(f"没有 prompt_id={prompt_id} 的结果。可能还在排队，或 ComfyUI 重启过。")
    parsed = routes._parse_history_entry(entry)
    if parsed.get("error"):
        return ToolResult(f"执行失败：{parsed['error']}", is_error=True)
    if not parsed.get("completed"):
        return ToolResult("还在跑，用 comfy_wait 等它完成。")
    outputs = _collect_outputs(parsed)
    lines = [f"✅ 完成，{len(outputs)} 个产物"]
    lines += [f"  · {o['filename']} → {o['url']}" for o in outputs]
    return ToolResult("\n".join(lines), outputs=outputs)


async def wait(args: Dict[str, Any]) -> ToolResult:
    prompt_id = args.get("prompt_id")
    if not prompt_id:
        raise ToolError("缺少 prompt_id")
    return await _wait_existing(str(prompt_id), args)


async def interrupt(args: Dict[str, Any]) -> ToolResult:
    """多种版本的中断入口，挨个试——不同 ComfyUI 版本暴露的位置不一样。"""
    attempts = [
        ("nodes.interrupt_processing", lambda: __import__("nodes").interrupt_processing()),
        (
            "model_management.interrupt_current_processing",
            lambda: __import__("comfy.model_management", fromlist=["x"])
            .interrupt_current_processing(),
        ),
    ]
    for label, call in attempts:
        try:
            call()
            return ToolResult(f"已发出中断（{label}）。")
        except Exception as exc:  # noqa: BLE001
            logger.debug("中断方式 %s 不可用: %s", label, exc)
    try:
        from server import PromptServer  # type: ignore

        PromptServer.instance.send_sync("interrupt", {"prompt_id": None})
        return ToolResult("已通过事件总线发出中断。")
    except Exception as exc:  # noqa: BLE001
        raise ToolError(f"无法中断：{exc}") from exc


async def refresh_tools(args: Dict[str, Any]) -> ToolResult:
    return ToolResult(
        "HTTP 端点每次都现扫，不需要刷新——重新调 comfy_list_workflows 就是最新的。"
        "（只有 stdio 版才有工具缓存。）"
    )


# ---------------------------------------------------------------- 素材与注册


async def upload_image(args: Dict[str, Any]) -> ToolResult:
    source = args.get("source")
    if not source:
        raise ToolError("缺少 source（URL / data URI / base64）")
    data, mime = media.fetch_bytes(str(source))
    ext = mimetypes.guess_extension(mime or "") or ".png"
    filename = args.get("filename") or f"upload_{uuid.uuid4().hex[:8]}{ext}"
    relative, absolute = media.save_to_input_dir(
        data, str(filename), str(args.get("subfolder") or "mcp_inputs")
    )
    return ToolResult(
        f"已存入 ComfyUI input 目录：{relative}\n"
        f"本地路径：{absolute}\n"
        "之后填图片端口直接写这个名字即可。"
    )


async def register_workflow(args: Dict[str, Any]) -> ToolResult:
    raw = args.get("workflow_json")
    if not raw:
        raise ToolError("缺少 workflow_json")
    try:
        workflow = json.loads(raw) if isinstance(raw, str) else raw
    except json.JSONDecodeError as exc:
        raise ToolError(f"workflow_json 不是合法 JSON：{exc}") from exc

    spec = scan_workflow(workflow, object_info=_object_info())
    name = str(args.get("name") or spec.tool_name or "workflow")
    target = os.path.join(routes.writable_workflow_dir(), f"{name}.json")
    if os.path.exists(target) and not args.get("overwrite"):
        raise ToolError(f"{target} 已存在。要覆盖请传 overwrite=true。")
    os.makedirs(os.path.dirname(target), exist_ok=True)
    with open(target, "w", encoding="utf-8") as fh:
        json.dump(workflow, fh, ensure_ascii=False, indent=2)
    return ToolResult(
        f"已注册：{name}\n工具名：{spec.tool_name}\n路径：{target}\n"
        "现在它就是一个 MCP 工具了，可以直接调。"
    )


async def delete_workflow(args: Dict[str, Any]) -> ToolResult:
    name = args.get("name")
    if not name:
        raise ToolError("缺少 name")
    target = os.path.join(routes.writable_workflow_dir(), f"{name}.json")
    if not os.path.exists(target):
        raise ToolError(f"没有 {target}。界面里保存的工作流删不了，只能删动态注册的。")
    os.remove(target)
    return ToolResult(f"已删除 {name}。")


# ---------------------------------------------------------------- 运行结果的组装


def _param_lines(params: Dict[str, Any]) -> List[str]:
    if not params:
        return []
    return mcp_graph.format_params(params, param_limit=12)


def _collect_outputs(parsed: Dict[str, Any]) -> List[Dict[str, Any]]:
    out = []
    for item in parsed.get("outputs") or []:
        kind = _artifact_kind(item.get("filename") or "")
        out.append(
            {
                "filename": item.get("filename"),
                "subfolder": item.get("subfolder") or "",
                "type": item.get("type") or "output",
                "kind": kind,
                "url": item.get("view_url") or "",
            }
        )
    return out


def _success_result(
    prompt_id: str,
    parsed: Dict[str, Any],
    elapsed: float,
    params: Dict[str, Any],
    saved: str,
    notes: Optional[List[str]] = None,
) -> ToolResult:
    outputs = _collect_outputs(parsed)
    lines = [f"✅ 完成：prompt_id={prompt_id}，耗时 {elapsed:.1f} 秒"]
    lines += _param_lines(params)
    probes = parsed.get("probes") or []
    for probe in probes:
        lines.append(f"探针 {probe.get('label')}：{probe.get('summary')}")
    if outputs:
        lines.append("产物：")
        lines += [f"  · {o['filename']}（{o['kind']}）" for o in outputs]
    else:
        lines.append("没有产物。图里要有 SaveImage / SaveVideo 这类输出节点才会登记。")
    for note in notes or []:
        lines.append(f"ℹ️ {note}")
    if saved:
        lines.append(saved)
    return ToolResult("\n".join(lines), outputs=outputs)


def _failure_text(prompt_id: str, parsed: Dict[str, Any], elapsed: float) -> str:
    lines = [f"❌ 执行失败：prompt_id={prompt_id}，跑了 {elapsed:.1f} 秒"]
    lines.append(f"报错：{parsed.get('error')}")
    lines.append("")
    lines.append("上面是 ComfyUI 报的原文。常见原因按这个顺序查：")
    lines.append("  · 模型文件名不对 → comfy_list_models(query=...)")
    lines.append("  · 显存不够 → 降分辨率 / 降帧数 / 换量化版本")
    lines.append("  · 必填输入没连 → comfy_validate_graph 再看一遍")
    return "\n".join(lines)


def _save_graph(graph: Dict[str, Any], args: Dict[str, Any]) -> str:
    """把 agent 连的图存成工作流；没写入口节点就补一个。"""
    tool_name = str(args.get("tool_name") or args.get("save_as") or "agent_graph")
    description = str(args.get("description") or "")
    has_manifest = False
    for node in graph.values():
        if isinstance(node, dict) and node.get("class_type") == MANIFEST_NODE:
            has_manifest = True
            node.setdefault("inputs", {}).update(
                {"tool_name": tool_name, "description": description or node["inputs"].get("description", "")}
            )
            break
    if not has_manifest:
        numeric = [int(k) for k in graph if str(k).isdigit()]
        graph[str(max(numeric) + 1) if numeric else "900"] = {
            "class_type": MANIFEST_NODE,
            "inputs": {
                "tool_name": tool_name,
                "description": description or f"由 agent 编排的工作流 {tool_name}",
                "output_kind": "auto",
                "enabled": True,
            },
        }
    name = str(args.get("save_as") or tool_name)
    target = os.path.join(routes.writable_workflow_dir(), f"{name}.json")
    if os.path.exists(target) and not args.get("overwrite"):
        return f"（{name}.json 已存在，没覆盖；要覆盖传 overwrite=true）"
    os.makedirs(os.path.dirname(target), exist_ok=True)
    with open(target, "w", encoding="utf-8") as fh:
        json.dump(graph, fh, ensure_ascii=False, indent=2)
    return f"已存成工作流 {name}（工具名 {tool_name}），下次直接调这个工具。"


# ---------------------------------------------------------------- 分发


DISPATCH = {
    "comfy_list_workflows": list_workflows,
    "comfy_describe_workflow": describe_workflow,
    "comfy_register_workflow": register_workflow,
    "comfy_delete_workflow": delete_workflow,
    "comfy_upload_image": upload_image,
    "comfy_list_input_images": list_input_images,
    "comfy_run_workflow": run_workflow,
    "comfy_result": result,
    "comfy_wait": wait,
    "comfy_queue_status": queue_status,
    "comfy_interrupt": interrupt,
    "comfy_refresh_tools": refresh_tools,
    "comfy_node_catalog": node_catalog,
    "comfy_node_schema": node_schema,
    "comfy_list_models": list_models,
    "comfy_validate_graph": validate_graph,
    "comfy_run_graph": run_graph,
}


async def call_tool(name: str, args: Dict[str, Any]) -> ToolResult:
    handler = DISPATCH.get(name)
    if handler is None:
        raise ToolError(f"没有这个工具：{name}")
    try:
        return await handler(args or {})
    except ToolError:
        raise
    except (ConversionError, PortError) as exc:
        raise ToolError(str(exc)) from exc
