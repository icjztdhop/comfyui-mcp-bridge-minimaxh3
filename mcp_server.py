#!/usr/bin/env python
"""ComfyUI MCP 服务器（stdio 传输）。

这个进程跑在 **AI 客户端那一侧**（WorkBuddy / Claude Desktop / Cursor 等），
通过 HTTP 跟 ComfyUI 说话。它只依赖 ``mcp`` 和 ``httpx``，
不导入 torch / ComfyUI 的任何东西——所以可以装在和 ComfyUI 不同的机器上。

核心设计：**一张工作流 = 一个 MCP 工具**
--------------------------------------
ComfyUI 里每张带 ``MCPWorkflowInput`` 节点的工作流，都会自动变成一个独立的 MCP
工具，工具名来自节点里填的 ``tool_name``，参数表来自工作流里的 ``MCP*Input``
端口节点。模型看到的是：

    minimax_h3_ref2v(prompt: str, ref_image_0: str, duration: float = 10.0, ...)

而不是"请构造一个 32 节点的 JSON 图"。模型不需要懂 ComfyUI。

执行链路
-------
1. ``POST /mcp/compile`` —— 工作流 + 参数 → API prompt（本插件的控制面，纯函数）
2. ``POST /prompt``      —— 官方接口入队
3. ``GET /history/{id}`` —— 官方接口轮询
4. ``GET /view?...``     —— 官方接口取产物

第 1 步之后全走 ComfyUI 官方接口，不碰内部实现，所以跨版本稳。

环境变量
-------
================================  ==========================================
``COMFY_URL``                     ComfyUI 地址，默认 ``http://127.0.0.1:8188``
``COMFY_MCP_TIMEOUT``             单次生成等待上限（秒），默认 900
``COMFY_MCP_OUTPUT_DIR``          产物下载目录，默认 ``~/comfy_mcp_outputs``
``COMFY_MCP_DOWNLOAD``            是否把产物下载到本地，默认 1
``COMFY_MCP_INLINE_IMAGES``       是否把图片内联回给模型看，默认 1
``COMFY_MCP_MAX_INLINE_BYTES``    单张内联图上限，默认 4194304（4MB）
``COMFY_MCP_MAX_INLINE_COUNT``    最多内联几张，默认 4
``COMFY_MCP_UPLOAD_LOCAL``        本地图片自动上传：auto/always/never，默认 auto
``COMFY_MCP_TOOL_PREFIX``         给工作流工具名加前缀，默认空
================================  ==========================================
"""

from __future__ import annotations

import asyncio
import base64
import inspect
import json
import logging
import mimetypes
import os
import re
import sys
import time
from typing import Any, Dict, List, Optional, Sequence, Tuple
from urllib.parse import urlparse

import httpx
import mcp.types as types
from mcp.server import NotificationOptions, Server
from mcp.server.stdio import stdio_server

logger = logging.getLogger("comfyui-mcp")

SERVER_NAME = "comfyui-bridge"
SERVER_VERSION = "1.0.0"


# --------------------------------------------------------------------- config


def _env_flag(name: str, default: bool) -> bool:
    raw = os.environ.get(name)
    if raw is None:
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on")


def _env_int(name: str, default: int) -> int:
    try:
        return int(float(os.environ.get(name) or default))
    except (TypeError, ValueError):
        return default


class Config:
    def __init__(self) -> None:
        self.comfy_url = (
            os.environ.get("COMFY_URL") or "http://127.0.0.1:8188"
        ).rstrip("/")
        self.timeout = float(_env_int("COMFY_MCP_TIMEOUT", 900))
        self.output_dir = os.environ.get("COMFY_MCP_OUTPUT_DIR") or os.path.join(
            os.path.expanduser("~"), "comfy_mcp_outputs"
        )
        self.download = _env_flag("COMFY_MCP_DOWNLOAD", True)
        self.inline_images = _env_flag("COMFY_MCP_INLINE_IMAGES", True)
        self.max_inline_bytes = _env_int("COMFY_MCP_MAX_INLINE_BYTES", 4 * 1024 * 1024)
        self.max_inline_count = _env_int("COMFY_MCP_MAX_INLINE_COUNT", 4)
        self.upload_local = (
            os.environ.get("COMFY_MCP_UPLOAD_LOCAL") or "auto"
        ).strip().lower()
        self.tool_prefix = os.environ.get("COMFY_MCP_TOOL_PREFIX") or ""
        self.refresh_ttl = float(_env_int("COMFY_MCP_REFRESH_TTL", 10))

    @property
    def comfy_is_local(self) -> bool:
        host = (urlparse(self.comfy_url).hostname or "").lower()
        return host in ("127.0.0.1", "localhost", "::1", "0.0.0.0", "")


CONFIG = Config()


# ------------------------------------------------------------------ pure logic

IMAGE_EXT = {".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp"}
VIDEO_EXT = {".mp4", ".webm", ".mkv", ".mov", ".avi", ".gif"}
AUDIO_EXT = {".wav", ".mp3", ".flac", ".ogg", ".m4a"}

# MCP 工具名规范比我们端口名严：只允许 [a-zA-Z0-9_-]
_TOOL_NAME_RE = re.compile(r"[^a-zA-Z0-9_-]+")


def mcp_tool_name(raw: str, prefix: str = "") -> str:
    """把工作流里的 tool_name 清成合法 MCP 工具名。"""
    cleaned = _TOOL_NAME_RE.sub("_", str(raw).strip()).strip("_-")
    name = f"{prefix}{cleaned}" if prefix else cleaned
    name = name or "workflow"
    return name[:64]


def classify_artifact(filename: str) -> str:
    ext = os.path.splitext(filename or "")[1].lower()
    if ext in VIDEO_EXT and ext != ".gif":
        return "video"
    if ext in IMAGE_EXT:
        return "image"
    if ext in AUDIO_EXT:
        return "audio"
    return "other"


def looks_like_local_file(value: Any) -> bool:
    """判断这个值是不是"本机上一个存在的文件路径"。"""
    if not isinstance(value, str):
        return False
    text = value.strip()
    if not text or "\n" in text:
        return False
    if text.startswith(("http://", "https://", "data:", "file://")):
        return False
    if len(text) > 4096:
        return False
    try:
        return os.path.isfile(text)
    except (OSError, ValueError):
        return False


def should_upload_local_files(config: Config) -> bool:
    if config.upload_local == "always":
        return True
    if config.upload_local == "never":
        return False
    # auto：ComfyUI 在别的机器上时才需要上传，本机直接传路径更省事
    return not config.comfy_is_local


def image_port_names(ports: Sequence[Dict[str, Any]]) -> List[str]:
    return [p["name"] for p in ports if p.get("kind") == "image"]


def safe_local_filename(prompt_id: str, filename: str, subfolder: str = "") -> str:
    """产物落盘名：带 prompt_id 前缀避免不同任务互相覆盖。"""
    base = os.path.basename(filename or "output.bin")
    tag = re.sub(r"[^a-zA-Z0-9]+", "", str(prompt_id))[:8] or "run"
    folder = re.sub(r"[^a-zA-Z0-9_-]+", "_", subfolder or "").strip("_")
    parts = [tag] + ([folder] if folder else []) + [base]
    return "_".join(parts)


# ----------------------------------------------------------------- http client


class ComfyError(RuntimeError):
    """跟 ComfyUI 通信或执行时出的错，消息会直接给模型看，所以要写清楚。"""


class ComfyClient:
    """ComfyUI HTTP 客户端。

    刻意做得很薄，方便测试时整体替换掉。
    """

    def __init__(self, config: Config) -> None:
        self.config = config
        self._client: Optional[httpx.AsyncClient] = None

    async def client(self) -> httpx.AsyncClient:
        if self._client is None:
            self._client = httpx.AsyncClient(
                base_url=self.config.comfy_url,
                timeout=httpx.Timeout(60.0, read=120.0),
                follow_redirects=True,
            )
        return self._client

    async def close(self) -> None:
        if self._client is not None:
            await self._client.aclose()
            self._client = None

    # -------------------------------------------------------------- primitives

    def _explain_connection_error(self, exc: Exception) -> ComfyError:
        return ComfyError(
            f"连不上 ComfyUI（{self.config.comfy_url}）: {exc}。"
            "请确认 ComfyUI 正在运行、地址正确，并且已经装好 comfyui-mcp-bridge 插件。"
        )

    async def get_json(self, path: str, **params: Any) -> Any:
        client = await self.client()
        try:
            response = await client.get(path, params={k: v for k, v in params.items() if v is not None})
        except httpx.HTTPError as exc:
            raise self._explain_connection_error(exc) from exc
        return self._unwrap(response, path)

    async def post_json(self, path: str, payload: Dict[str, Any]) -> Any:
        client = await self.client()
        try:
            response = await client.post(path, json=payload)
        except httpx.HTTPError as exc:
            raise self._explain_connection_error(exc) from exc
        return self._unwrap(response, path)

    async def delete_json(self, path: str) -> Any:
        client = await self.client()
        try:
            response = await client.delete(path)
        except httpx.HTTPError as exc:
            raise self._explain_connection_error(exc) from exc
        return self._unwrap(response, path)

    async def get_bytes(self, path: str, **params: Any) -> bytes:
        client = await self.client()
        try:
            response = await client.get(path, params=params)
            response.raise_for_status()
        except httpx.HTTPError as exc:
            raise self._explain_connection_error(exc) from exc
        return response.content

    def _unwrap(self, response: httpx.Response, path: str) -> Any:
        try:
            data = response.json()
        except ValueError:
            if response.status_code >= 400:
                raise ComfyError(
                    f"{path} 返回 HTTP {response.status_code}: "
                    f"{response.text[:400]}"
                )
            return response.text

        if response.status_code >= 400 or (
            isinstance(data, dict) and data.get("ok") is False
        ):
            raise ComfyError(_format_comfy_error(path, response.status_code, data))
        return data

    # ------------------------------------------------------------ bridge (mcp)

    async def bridge_ping(self) -> Dict[str, Any]:
        return await self.get_json("/mcp/ping")

    async def list_workflows(self, include_all: bool = False) -> Dict[str, Any]:
        return await self.get_json("/mcp/workflows", all="1" if include_all else None)

    async def describe_workflow(self, name: str, include_prompt: bool = False) -> Dict[str, Any]:
        return await self.get_json(
            f"/mcp/workflows/{name}", prompt="1" if include_prompt else None
        )

    async def register_workflow(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        return await self.post_json("/mcp/workflows", payload)

    async def delete_workflow(self, name: str) -> Dict[str, Any]:
        return await self.delete_json(f"/mcp/workflows/{name}")

    async def compile_prompt(
        self,
        workflow: Any,
        inputs: Dict[str, Any],
        overrides: Optional[Dict[str, Any]] = None,
        strict: bool = True,
    ) -> Dict[str, Any]:
        return await self.post_json(
            "/mcp/compile",
            {
                "workflow": workflow,
                "inputs": inputs,
                "overrides": overrides or {},
                "strict": strict,
            },
        )

    async def upload(self, source: str, filename: str, subfolder: str = "mcp_inputs") -> Dict[str, Any]:
        return await self.post_json(
            "/mcp/upload",
            {"source": source, "filename": filename, "subfolder": subfolder},
        )

    async def list_input_images(self, prefix: str = "", limit: int = 200) -> Dict[str, Any]:
        return await self.get_json("/mcp/input-images", prefix=prefix or None, limit=limit)

    # ----------------------------------------------------------- official api

    async def queue_prompt(self, prompt: Dict[str, Any], client_id: str) -> Dict[str, Any]:
        return await self.post_json("/prompt", {"prompt": prompt, "client_id": client_id})

    async def history(self, prompt_id: str) -> Optional[Dict[str, Any]]:
        data = await self.get_json(f"/history/{prompt_id}")
        if isinstance(data, dict):
            return data.get(prompt_id)
        return None

    async def queue_status(self) -> Dict[str, Any]:
        return await self.get_json("/queue")

    async def interrupt(self) -> Any:
        return await self.post_json("/interrupt", {})

    async def view(self, filename: str, subfolder: str = "", type_: str = "output") -> bytes:
        return await self.get_bytes(
            "/view", filename=filename, subfolder=subfolder, type=type_
        )


def _format_comfy_error(path: str, status: int, data: Any) -> str:
    """把 ComfyUI / 桥接层的报错整理成模型看得懂的一句话。"""
    if isinstance(data, dict):
        if data.get("error") and isinstance(data["error"], str):
            message = data["error"]
        elif isinstance(data.get("error"), dict):
            err = data["error"]
            message = err.get("message") or json.dumps(err, ensure_ascii=False)
            if err.get("details"):
                message += f"（{err['details']}）"
        else:
            message = json.dumps(data, ensure_ascii=False)[:600]

        node_errors = data.get("node_errors")
        if node_errors:
            details = []
            for node_id, info in list(node_errors.items())[:5]:
                errors = info.get("errors") if isinstance(info, dict) else None
                if isinstance(errors, list):
                    for item in errors[:3]:
                        details.append(
                            f"节点 {node_id} "
                            f"{(info or {}).get('class_type', '')}: "
                            f"{item.get('message')} {item.get('details', '')}".strip()
                        )
                else:
                    details.append(f"节点 {node_id}: {info}")
            if details:
                message += " | " + " ; ".join(details)
        return f"{path} 失败（HTTP {status}）: {message}"
    return f"{path} 失败（HTTP {status}）: {str(data)[:400]}"


# ------------------------------------------------------------- workflow runner


class WorkflowRegistry:
    """缓存 ComfyUI 那边可用的工作流，并映射成 MCP 工具。"""

    def __init__(self, client: ComfyClient, config: Config) -> None:
        self.client = client
        self.config = config
        self._tools: Dict[str, Dict[str, Any]] = {}
        self._fetched_at = 0.0
        self._last_error: Optional[str] = None

    async def refresh(self, force: bool = False) -> Dict[str, Dict[str, Any]]:
        fresh = time.time() - self._fetched_at < self.config.refresh_ttl
        if self._tools and fresh and not force:
            return self._tools

        try:
            data = await self.client.list_workflows()
        except ComfyError as exc:
            self._last_error = str(exc)
            # 拿不到就沿用旧缓存，别把已有工具凭空抹掉
            return self._tools

        self._last_error = None
        tools: Dict[str, Dict[str, Any]] = {}
        for entry in data.get("workflows") or []:
            if not entry.get("enabled", True):
                continue
            name = mcp_tool_name(
                entry.get("tool_name") or entry.get("workflow") or "workflow",
                self.config.tool_prefix,
            )
            suffix = 2
            while name in tools:
                name = f"{name[:60]}_{suffix}"
                suffix += 1
            tools[name] = entry

        self._tools = tools
        self._fetched_at = time.time()
        for problem in data.get("problems") or []:
            logger.warning(
                "[MCP] 工作流 %s 加载失败: %s",
                problem.get("workflow"),
                problem.get("error"),
            )
        return self._tools

    @property
    def last_error(self) -> Optional[str]:
        return self._last_error

    def get(self, tool_name: str) -> Optional[Dict[str, Any]]:
        return self._tools.get(tool_name)

    def as_mcp_tools(self) -> List[types.Tool]:
        result: List[types.Tool] = []
        for name, entry in sorted(self._tools.items()):
            description = (entry.get("description") or "").strip()
            if not description:
                description = (
                    f"运行 ComfyUI 工作流 '{entry.get('workflow')}'。"
                    "（该工作流的 MCPWorkflowInput 节点没填说明，"
                    "建议去 ComfyUI 里补上，模型才知道什么时候该用它。）"
                )
            kind = entry.get("output_kind", "auto")
            description += f"\n产出类型: {kind}。生成可能耗时较久，请耐心等待返回。"
            result.append(
                types.Tool(
                    name=name,
                    description=description,
                    inputSchema=entry.get("input_schema")
                    or {"type": "object", "properties": {}},
                )
            )
        return result


async def prepare_inputs(
    client: ComfyClient,
    config: Config,
    ports: Sequence[Dict[str, Any]],
    inputs: Dict[str, Any],
) -> Tuple[Dict[str, Any], List[str]]:
    """把参数里的"本机图片路径"换成 ComfyUI 那边能读到的文件名。

    ComfyUI 在本机时不用动（节点直接读绝对路径）；在远程机器上时，
    本机路径对它毫无意义，所以先上传。
    """
    notes: List[str] = []
    if not should_upload_local_files(config):
        return dict(inputs), notes

    image_ports = set(image_port_names(ports))
    prepared = dict(inputs)

    for key, value in list(prepared.items()):
        if key not in image_ports:
            continue
        candidates = value if isinstance(value, (list, tuple)) else [value]
        replaced: List[str] = []
        changed = False
        for item in candidates:
            if not looks_like_local_file(item):
                replaced.append(item)
                continue
            path = str(item).strip()
            try:
                with open(path, "rb") as handle:
                    raw = handle.read()
            except OSError as exc:
                raise ComfyError(f"读不到本地图片 '{path}': {exc}") from exc
            mime = mimetypes.guess_type(path)[0] or "application/octet-stream"
            data_uri = f"data:{mime};base64," + base64.b64encode(raw).decode("ascii")
            result = await client.upload(data_uri, os.path.basename(path))
            replaced.append(result.get("name"))
            changed = True
            notes.append(
                f"本地图片已上传到 ComfyUI: {os.path.basename(path)} -> {result.get('name')}"
            )
        if changed:
            prepared[key] = replaced if isinstance(value, (list, tuple)) else replaced[0]

    return prepared, notes


def parse_history_outputs(entry: Dict[str, Any]) -> Dict[str, Any]:
    """从官方 /history 条目里抽出状态和产物。"""
    status_info = entry.get("status") or {}
    completed = bool(status_info.get("completed"))
    status_str = status_info.get("status_str") or ("success" if completed else "running")

    error_message = None
    for message in status_info.get("messages") or []:
        if isinstance(message, (list, tuple)) and len(message) >= 2:
            event, data = message[0], message[1]
            if event == "execution_error" and isinstance(data, dict):
                error_message = (
                    f"节点 {data.get('node_id')} ({data.get('node_type')}) 执行失败: "
                    f"{data.get('exception_type')}: {data.get('exception_message')}"
                )
            elif event == "execution_interrupted" and not error_message:
                error_message = "任务被中断"

    artifacts: List[Dict[str, Any]] = []
    for node_id, node_output in (entry.get("outputs") or {}).items():
        if not isinstance(node_output, dict):
            continue
        for slot, value in node_output.items():
            if not isinstance(value, list):
                continue
            for item in value:
                if not isinstance(item, dict) or not item.get("filename"):
                    continue
                artifacts.append(
                    {
                        "node_id": node_id,
                        "slot": slot,
                        "filename": item["filename"],
                        "subfolder": item.get("subfolder", ""),
                        "type": item.get("type", "output"),
                        "kind": classify_artifact(item["filename"]),
                    }
                )

    return {
        "status": "error" if error_message else status_str,
        "completed": completed,
        "error": error_message,
        "artifacts": artifacts,
    }


async def wait_for_result(
    client: ComfyClient, prompt_id: str, timeout: float, interval: float = 1.0
) -> Dict[str, Any]:
    deadline = time.time() + timeout
    while time.time() < deadline:
        entry = await client.history(prompt_id)
        if entry:
            parsed = parse_history_outputs(entry)
            if parsed["completed"] or parsed["error"]:
                return parsed
        await asyncio.sleep(interval)
    raise ComfyError(
        f"等了 {timeout:.0f} 秒还没完成（prompt_id={prompt_id}）。"
        f"任务可能还在跑，稍后用 comfy_result 查询这个 prompt_id 即可，不用重新提交。"
    )


async def collect_artifacts(
    client: ComfyClient,
    config: Config,
    prompt_id: str,
    artifacts: List[Dict[str, Any]],
) -> Tuple[List[Dict[str, Any]], List[types.ImageContent]]:
    """下载产物到本地，并按需把图片内联回给模型。"""
    enriched: List[Dict[str, Any]] = []
    inline: List[types.ImageContent] = []
    inline_budget = config.max_inline_count if config.inline_images else 0

    for item in artifacts:
        record = dict(item)
        record["view_url"] = (
            f"{config.comfy_url}/view?filename={item['filename']}"
            f"&subfolder={item['subfolder']}&type={item['type']}"
        )

        need_bytes = config.download or (
            inline_budget > 0 and item["kind"] == "image"
        )
        raw: Optional[bytes] = None
        if need_bytes:
            try:
                raw = await client.view(
                    item["filename"], item["subfolder"], item["type"]
                )
            except ComfyError as exc:
                record["download_error"] = str(exc)

        if raw is not None:
            record["size"] = len(raw)
            if config.download:
                os.makedirs(config.output_dir, exist_ok=True)
                local = os.path.join(
                    config.output_dir,
                    safe_local_filename(prompt_id, item["filename"], item["subfolder"]),
                )
                try:
                    with open(local, "wb") as handle:
                        handle.write(raw)
                    record["local_path"] = local
                except OSError as exc:
                    record["download_error"] = f"落盘失败: {exc}"

            if (
                inline_budget > 0
                and item["kind"] == "image"
                and len(raw) <= config.max_inline_bytes
            ):
                mime = mimetypes.guess_type(item["filename"])[0] or "image/png"
                inline.append(
                    types.ImageContent(
                        type="image",
                        data=base64.b64encode(raw).decode("ascii"),
                        mimeType=mime,
                    )
                )
                inline_budget -= 1
                record["inlined"] = True

        enriched.append(record)

    return enriched, inline


def summarize_run(
    tool_label: str,
    prompt_id: str,
    result: Dict[str, Any],
    artifacts: List[Dict[str, Any]],
    notes: List[str],
    elapsed: float,
) -> str:
    lines = [f"✅ {tool_label} 完成（{elapsed:.1f} 秒，prompt_id={prompt_id}）"]
    if not artifacts:
        lines.append("⚠️ 工作流没有产出任何文件。检查工作流里是否接了 SaveImage / SaveVideo 之类的输出节点。")
    else:
        lines.append(f"产物 {len(artifacts)} 个：")
        for item in artifacts:
            bits = [f"  - [{item['kind']}] {item['filename']}"]
            if item.get("local_path"):
                bits.append(f"已保存到 {item['local_path']}")
            if item.get("size"):
                bits.append(f"{item['size'] / 1024:.0f} KB")
            if item.get("download_error"):
                bits.append(f"（下载失败: {item['download_error']}）")
            lines.append("  ".join(bits))
            lines.append(f"    在线查看: {item['view_url']}")
    for note in notes:
        lines.append(f"ℹ️ {note}")
    if result.get("status") and result["status"] not in ("success",):
        lines.append(f"状态: {result['status']}")
    return "\n".join(lines)


async def run_workflow_tool(
    client: ComfyClient,
    config: Config,
    entry: Dict[str, Any],
    arguments: Dict[str, Any],
    tool_label: str,
    overrides: Optional[Dict[str, Any]] = None,
    wait: bool = True,
    timeout: Optional[float] = None,
) -> List[types.ContentBlock]:
    """跑一张工作流：编译 → 入队 → 等结果 → 取产物。"""
    started = time.time()
    workflow_ref = entry.get("workflow") or entry.get("tool_name")

    prepared, notes = await prepare_inputs(
        client, config, entry.get("ports") or [], arguments
    )

    compiled = await client.compile_prompt(
        workflow_ref, prepared, overrides=overrides, strict=True
    )
    notes.extend(compiled.get("notes") or [])

    queued = await client.queue_prompt(
        compiled["prompt"], client_id=f"mcp-{os.getpid()}"
    )
    prompt_id = queued.get("prompt_id")
    if not prompt_id:
        raise ComfyError(f"入队后没拿到 prompt_id，ComfyUI 返回: {queued}")

    if not wait:
        return [
            types.TextContent(
                type="text",
                text=(
                    f"已提交 {tool_label}，prompt_id={prompt_id}。"
                    f"用 comfy_result 查询这个 prompt_id 取结果。"
                ),
            )
        ]

    result = await wait_for_result(
        client, prompt_id, timeout if timeout is not None else config.timeout
    )
    if result.get("error"):
        raise ComfyError(
            f"{tool_label} 执行失败（prompt_id={prompt_id}）: {result['error']}"
        )

    artifacts, inline = await collect_artifacts(
        client, config, prompt_id, result["artifacts"]
    )

    blocks: List[types.ContentBlock] = [
        types.TextContent(
            type="text",
            text=summarize_run(
                tool_label, prompt_id, result, artifacts, notes, time.time() - started
            ),
        )
    ]
    blocks.extend(inline)
    return blocks


# --------------------------------------------------------------- builtin tools

BUILTIN_TOOLS: List[types.Tool] = [
    types.Tool(
        name="comfy_list_workflows",
        description=(
            "列出 ComfyUI 上所有可用的工作流及其参数表。"
            "每张带 MCPWorkflowInput 节点的工作流都已经是一个独立工具，"
            "通常直接调那个工具就行；这个接口用于排查'工具怎么没出现'。"
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "include_all": {
                    "type": "boolean",
                    "description": "连没配 MCPWorkflowInput / 被禁用的工作流也一起列出，用于排查问题。",
                    "default": False,
                }
            },
            "additionalProperties": False,
        },
    ),
    types.Tool(
        name="comfy_describe_workflow",
        description="查看某张工作流的完整端口表、JSON Schema 和告警。排查参数怎么传时用。",
        inputSchema={
            "type": "object",
            "properties": {
                "workflow": {"type": "string", "description": "工作流名（不含 .json）"},
                "include_prompt": {
                    "type": "boolean",
                    "description": "顺便返回编译出来的 API prompt，用于深度调试。",
                    "default": False,
                },
            },
            "required": ["workflow"],
            "additionalProperties": False,
        },
    ),
    types.Tool(
        name="comfy_register_workflow",
        description=(
            "把一整张工作流 JSON 通过网络注册到 ComfyUI，注册后立刻变成一个新的 MCP 工具。"
            "工作流里必须有 MCPWorkflowInput 节点（定义工具名和说明），"
            "参数用 MCPImageInput / MCPTextInput / MCPIntInput / MCPFloatInput / MCPBooleanInput 节点声明。"
            "支持 ComfyUI 界面导出的 UI 格式，也支持 API 格式。"
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "workflow_json": {
                    "type": "string",
                    "description": "完整的工作流 JSON 字符串。",
                },
                "name": {
                    "type": "string",
                    "description": "存盘用的名字，默认取 MCPWorkflowInput 里的 tool_name。",
                },
                "overwrite": {
                    "type": "boolean",
                    "description": "同名已存在时是否覆盖。",
                    "default": False,
                },
            },
            "required": ["workflow_json"],
            "additionalProperties": False,
        },
    ),
    types.Tool(
        name="comfy_delete_workflow",
        description="删除一张之前动态注册的工作流（只能删可写目录里的，界面保存的动不了）。",
        inputSchema={
            "type": "object",
            "properties": {"name": {"type": "string"}},
            "required": ["name"],
            "additionalProperties": False,
        },
    ),
    types.Tool(
        name="comfy_upload_image",
        description=(
            "把图片存进 ComfyUI 的 input 目录，返回可复用的文件名。"
            "注意：图片端口本来就直接接受 URL / data URI / 绝对路径，"
            "一般不用先上传；只有同一张图要反复用、想省流量时才需要。"
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "source": {
                    "type": "string",
                    "description": "http(s) URL、data URI，或裸 base64。",
                },
                "filename": {"type": "string", "description": "建议的文件名。"},
                "subfolder": {"type": "string", "description": "input 下的子目录，默认 mcp_inputs。"},
            },
            "required": ["source"],
            "additionalProperties": False,
        },
    ),
    types.Tool(
        name="comfy_list_input_images",
        description="列出 ComfyUI input 目录里已有的图片，用于复用之前上传过的素材。",
        inputSchema={
            "type": "object",
            "properties": {
                "prefix": {"type": "string", "description": "按前缀过滤。"},
                "limit": {"type": "integer", "default": 200},
            },
            "additionalProperties": False,
        },
    ),
    types.Tool(
        name="comfy_run_workflow",
        description=(
            "通用逃生通道：按名字跑任意工作流，还能用 overrides 改工作流里没设成端口的任意节点参数。"
            "常规生成请优先用工作流自己的专属工具。"
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "workflow": {"type": "string", "description": "工作流名，或内联工作流 JSON 字符串。"},
                "inputs": {
                    "type": "object",
                    "description": "命名端口参数，{端口名: 值}。",
                    "additionalProperties": True,
                },
                "overrides": {
                    "type": "object",
                    "description": (
                        "改任意节点的任意输入，键写 '节点ID.输入名' 或 '节点标题.输入名'，"
                        "例如 '115.megapixels' 或 'Int (Full).value'。"
                    ),
                    "additionalProperties": True,
                },
                "wait": {
                    "type": "boolean",
                    "description": "false 则提交完就返回 prompt_id，不等结果。",
                    "default": True,
                },
                "timeout": {"type": "number", "description": "等待上限（秒）。"},
            },
            "required": ["workflow"],
            "additionalProperties": False,
        },
    ),
    types.Tool(
        name="comfy_result",
        description="按 prompt_id 查任务结果并取回产物。等待超时后用它继续拿结果，不用重新提交。",
        inputSchema={
            "type": "object",
            "properties": {"prompt_id": {"type": "string"}},
            "required": ["prompt_id"],
            "additionalProperties": False,
        },
    ),
    types.Tool(
        name="comfy_queue_status",
        description="看 ComfyUI 当前队列：正在跑什么、排了几个。",
        inputSchema={"type": "object", "properties": {}, "additionalProperties": False},
    ),
    types.Tool(
        name="comfy_interrupt",
        description="中断 ComfyUI 当前正在执行的任务。",
        inputSchema={"type": "object", "properties": {}, "additionalProperties": False},
    ),
    types.Tool(
        name="comfy_refresh_tools",
        description="重新扫描 ComfyUI 上的工作流并刷新工具列表。在 ComfyUI 里新存了工作流后调它。",
        inputSchema={"type": "object", "properties": {}, "additionalProperties": False},
    ),
]

BUILTIN_TOOL_NAMES = {tool.name for tool in BUILTIN_TOOLS}


def _text(payload: Any) -> List[types.ContentBlock]:
    if isinstance(payload, str):
        return [types.TextContent(type="text", text=payload)]
    return [
        types.TextContent(
            type="text", text=json.dumps(payload, ensure_ascii=False, indent=2)
        )
    ]


# ---------------------------------------------------------------------- server


def build_server(client: ComfyClient, config: Config) -> Tuple[Server, WorkflowRegistry]:
    registry = WorkflowRegistry(client, config)

    # MCP SDK 2.0 把低层 Server 的 @list_tools()/@call_tool() 装饰器换成了
    # 构造函数参数 on_list_tools/on_call_tool，两套 API 都得支持——
    # 1.x 还广泛存在于现有客户端环境里。
    server_params = inspect.signature(Server.__init__).parameters
    modern_api = "on_call_tool" in server_params

    # 2.x 的通知要靠 handler 传进来的 ctx.session；1.x 走 server.request_context。
    session_holder: Dict[str, Any] = {"session": None}
    server_box: Dict[str, Any] = {}

    async def notify_tools_changed() -> None:
        session = session_holder.get("session")
        if session is None:
            try:
                session = server_box["server"].request_context.session
            except Exception:  # noqa: BLE001
                return
        try:
            await session.send_tool_list_changed()
        except Exception:  # noqa: BLE001
            pass  # 客户端不支持这个通知就算了，不影响功能

    async def handle_list_tools() -> List[types.Tool]:
        await registry.refresh()
        tools = list(BUILTIN_TOOLS) + registry.as_mcp_tools()
        if registry.last_error:
            tools = [
                types.Tool(
                    name="comfy_connection_problem",
                    description=(
                        "⚠️ 当前连不上 ComfyUI，所以工作流工具没能加载。"
                        f"原因: {registry.last_error} "
                        "调用本工具可以看到诊断信息和排查建议。"
                    ),
                    inputSchema={
                        "type": "object",
                        "properties": {},
                        "additionalProperties": False,
                    },
                )
            ] + tools
        return tools

    async def handle_call_tool(
        name: str, arguments: Optional[Dict[str, Any]]
    ) -> List[types.ContentBlock]:
        args = arguments or {}

        if name == "comfy_connection_problem":
            return _text(
                {
                    "comfy_url": config.comfy_url,
                    "error": registry.last_error,
                    "排查建议": [
                        "确认 ComfyUI 已启动，浏览器能打开 " + config.comfy_url,
                        "确认 comfyui-mcp-bridge 已放进 ComfyUI/custom_nodes/ 并重启过",
                        f"直接访问 {config.comfy_url}/mcp/ping 应该返回 ok",
                        "如果 ComfyUI 不在本机，检查 COMFY_URL 环境变量和防火墙",
                    ],
                }
            )

        if name == "comfy_list_workflows":
            data = await client.list_workflows(bool(args.get("include_all")))
            summary = {
                "工作流数": len(data.get("workflows") or []),
                "workflows": [
                    {
                        "工具名": mcp_tool_name(
                            entry.get("tool_name") or "", config.tool_prefix
                        ),
                        "workflow": entry.get("workflow"),
                        "说明": entry.get("description"),
                        "产出": entry.get("output_kind"),
                        "端口": [
                            {
                                "name": port["name"],
                                "kind": port["kind"],
                                "required": port["required"],
                                "default": port.get("default"),
                                "说明": port.get("description"),
                            }
                            for port in entry.get("ports") or []
                        ],
                        "告警": entry.get("warnings"),
                    }
                    for entry in data.get("workflows") or []
                ],
                "加载失败的工作流": data.get("problems") or [],
            }
            return _text(summary)

        if name == "comfy_describe_workflow":
            data = await client.describe_workflow(
                str(args["workflow"]), bool(args.get("include_prompt"))
            )
            return _text(data)

        if name == "comfy_register_workflow":
            raw = args["workflow_json"]
            try:
                workflow = json.loads(raw) if isinstance(raw, str) else raw
            except json.JSONDecodeError as exc:
                raise ComfyError(f"workflow_json 不是合法 JSON: {exc}") from exc
            data = await client.register_workflow(
                {
                    "workflow": workflow,
                    "name": args.get("name"),
                    "overwrite": bool(args.get("overwrite")),
                }
            )
            await registry.refresh(force=True)
            await notify_tools_changed()
            tool_name = mcp_tool_name(data.get("tool_name") or "", config.tool_prefix)
            return _text(
                {
                    "已注册": data.get("workflow"),
                    "新工具名": tool_name,
                    "端口": [p["name"] for p in data.get("ports") or []],
                    "告警": data.get("warnings"),
                    "提示": f"现在可以直接调用工具 {tool_name}",
                }
            )

        if name == "comfy_delete_workflow":
            data = await client.delete_workflow(str(args["name"]))
            await registry.refresh(force=True)
            await notify_tools_changed()
            return _text(data)

        if name == "comfy_upload_image":
            data = await client.upload(
                str(args["source"]),
                str(args.get("filename") or "upload.png"),
                str(args.get("subfolder") or "mcp_inputs"),
            )
            return _text(data)

        if name == "comfy_list_input_images":
            data = await client.list_input_images(
                str(args.get("prefix") or ""), int(args.get("limit") or 200)
            )
            return _text(data)

        if name == "comfy_queue_status":
            data = await client.queue_status()
            running = data.get("queue_running") or []
            pending = data.get("queue_pending") or []
            return _text(
                {
                    "正在执行": len(running),
                    "排队中": len(pending),
                    "running_prompt_ids": [
                        item[1] for item in running if isinstance(item, list) and len(item) > 1
                    ],
                }
            )

        if name == "comfy_interrupt":
            await client.interrupt()
            return _text("已发送中断请求。")

        if name == "comfy_refresh_tools":
            tools = await registry.refresh(force=True)
            await notify_tools_changed()
            if registry.last_error:
                raise ComfyError(registry.last_error)
            return _text(
                {
                    "工具数": len(tools),
                    "工具名": sorted(tools),
                }
            )

        if name == "comfy_result":
            prompt_id = str(args["prompt_id"])
            entry = await client.history(prompt_id)
            if not entry:
                return _text(
                    f"prompt_id={prompt_id} 还没有结果。可能仍在排队或执行中，"
                    "稍后再查；也可能这个 id 不存在。"
                )
            parsed = parse_history_outputs(entry)
            if parsed.get("error"):
                raise ComfyError(f"任务失败: {parsed['error']}")
            artifacts, inline = await collect_artifacts(
                client, config, prompt_id, parsed["artifacts"]
            )
            blocks: List[types.ContentBlock] = [
                types.TextContent(
                    type="text",
                    text=summarize_run(
                        f"任务 {prompt_id}", prompt_id, parsed, artifacts, [], 0.0
                    ),
                )
            ]
            blocks.extend(inline)
            return blocks

        if name == "comfy_run_workflow":
            workflow_ref = str(args["workflow"])
            inline = workflow_ref.lstrip().startswith("{")
            entry: Optional[Dict[str, Any]] = None

            if inline:
                # 内联 JSON 不能塞进 URL 路径去 describe，直接交给 compile（走请求体）。
                # 代价是拿不到端口表，本地图片自动上传这一步就跳过了。
                entry = {"workflow": workflow_ref, "ports": []}
            else:
                await registry.refresh()
                for candidate in registry._tools.values():  # noqa: SLF001
                    if candidate.get("workflow") == workflow_ref:
                        entry = candidate
                        break
                if entry is None:
                    # 没在缓存里（比如界面里刚存的），现问一次
                    entry = await client.describe_workflow(workflow_ref)
                    entry.setdefault("workflow", workflow_ref)
            return await run_workflow_tool(
                client,
                config,
                entry,
                dict(args.get("inputs") or {}),
                tool_label=f"工作流 {workflow_ref}",
                overrides=dict(args.get("overrides") or {}),
                wait=args.get("wait", True) is not False,
                timeout=float(args["timeout"]) if args.get("timeout") else None,
            )

        # ------------------------------------------------ 动态工作流工具
        await registry.refresh()
        entry = registry.get(name)
        if entry is None:
            await registry.refresh(force=True)
            entry = registry.get(name)
        if entry is None:
            available = sorted(BUILTIN_TOOL_NAMES | set(registry._tools))  # noqa: SLF001
            raise ComfyError(f"没有叫 '{name}' 的工具。当前可用: {available}")

        return await run_workflow_tool(
            client, config, entry, args, tool_label=f"工具 {name}"
        )

    # ------------------------------------------------------------ 版本适配接线

    if modern_api:

        async def on_list_tools(ctx: Any, _params: Any) -> Any:
            session_holder["session"] = getattr(ctx, "session", None)
            return types.ListToolsResult(tools=await handle_list_tools())

        async def on_call_tool(ctx: Any, params: Any) -> Any:
            session_holder["session"] = getattr(ctx, "session", None)
            try:
                blocks = await handle_call_tool(
                    params.name, getattr(params, "arguments", None)
                )
                return types.CallToolResult(content=blocks)
            except Exception as exc:  # noqa: BLE001
                # 让模型看到可读的失败原因，它才有机会改参数重试
                return types.CallToolResult(
                    content=[types.TextContent(type="text", text=_error_text(exc))],
                    isError=True,
                )

        server = Server(
            SERVER_NAME,
            version=SERVER_VERSION,
            on_list_tools=on_list_tools,
            on_call_tool=on_call_tool,
        )
    else:
        server = Server(SERVER_NAME, version=SERVER_VERSION)
        server.list_tools()(handle_list_tools)  # type: ignore[attr-defined]
        server.call_tool()(handle_call_tool)  # type: ignore[attr-defined]

    server_box["server"] = server
    return server, registry


def _error_text(exc: BaseException) -> str:
    if isinstance(exc, ComfyError):
        return f"❌ {exc}"
    return f"❌ {type(exc).__name__}: {exc}"


async def amain() -> None:
    logging.basicConfig(
        level=os.environ.get("COMFY_MCP_LOG", "INFO").upper(),
        stream=sys.stderr,  # stdout 是 MCP 通道，日志绝对不能往那儿写
        format="[comfy-mcp] %(levelname)s %(message)s",
    )
    client = ComfyClient(CONFIG)
    server, _registry = build_server(client, CONFIG)

    logger.info("ComfyUI: %s", CONFIG.comfy_url)
    logger.info("产物目录: %s", CONFIG.output_dir)

    try:
        async with stdio_server() as (read_stream, write_stream):
            await server.run(
                read_stream,
                write_stream,
                server.create_initialization_options(
                    notification_options=NotificationOptions(tools_changed=True)
                ),
            )
    finally:
        await client.close()


def main() -> None:
    try:
        asyncio.run(amain())
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
