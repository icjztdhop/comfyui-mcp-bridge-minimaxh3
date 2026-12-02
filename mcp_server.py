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
import shutil
import subprocess
import sys
import tempfile
import time
from typing import Any, Dict, List, Optional, Sequence, Tuple
from urllib.parse import urlparse

import httpx
import mcp.types as types
from mcp.server import NotificationOptions, Server
from mcp.server.stdio import stdio_server

import mcp_graph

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
        # 系统代理默认**不**生效：ComfyUI 常挂在非标准端口（8188 经 frp 转发），
        # 一旦被 http_proxy 劫持，表现为 "Empty reply from server" / 连上但 0 字节，
        # 排查起来极费时间。要显式走代理，宁可单独给 COMFY_PROXY。
        self.trust_env = _env_flag("COMFY_HTTP_TRUST_ENV", False)
        self.proxy = (os.environ.get("COMFY_PROXY") or "").strip() or None
        # 视频产物没法直接给模型「看」，截一张首帧当封面内联回去
        self.video_poster = _env_flag("COMFY_MCP_VIDEO_POSTER", True)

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
            kwargs: Dict[str, Any] = {
                "base_url": self.config.comfy_url,
                "timeout": httpx.Timeout(60.0, read=120.0),
                "follow_redirects": True,
                # trust_env=False：不吃 http_proxy/https_proxy，否则本机全局代理会
                # 劫持 ComfyUI 的非标准端口（frp 转发的 8188）。
                "trust_env": self.config.trust_env,
            }
            if self.config.proxy:
                kwargs["proxy"] = self.config.proxy
            try:
                self._client = httpx.AsyncClient(**kwargs)
            except TypeError:
                # httpx < 0.26 用 proxies=，没有 proxy= 这个关键字
                if "proxy" in kwargs:
                    kwargs["proxies"] = kwargs.pop("proxy")
                self._client = httpx.AsyncClient(**kwargs)
        return self._client

    async def close(self) -> None:
        if self._client is not None:
            await self._client.aclose()
            self._client = None

    # -------------------------------------------------------------- primitives

    def _explain_connection_error(self, exc: Exception) -> ComfyError:
        text = (
            f"连不上 ComfyUI（{self.config.comfy_url}）: {exc}。"
            "请确认 ComfyUI 正在运行、地址正确，并且已经装好 comfyui-mcp-bridge 插件。"
        )
        if isinstance(exc, (httpx.RemoteProtocolError, httpx.ReadError)) or "Empty reply" in str(exc):
            text += (
                " 这类『连上但立刻断开』的现象九成是本机代理劫持了非标准端口："
                "该服务器默认不吃系统代理（COMFY_HTTP_TRUST_ENV=0）；"
                "如果确实要走代理，请显式设置 COMFY_PROXY=http://127.0.0.1:7897。"
            )
        elif self.config.trust_env:
            text += (
                " 当前 COMFY_HTTP_TRUST_ENV=1，请求会经过环境变量里的代理；"
                "如果代理并不覆盖该地址，请改成 0 再试。"
            )
        return ComfyError(text)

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

    async def progress(self, prompt_id: str) -> Dict[str, Any]:
        """插件旁路捕获的执行进度。

        老版本插件没有这个路由，取不到就返回空 dict —— 进度只是锦上添花，
        不能让一次 404 把整次生成搞掉。
        """
        try:
            data = await self.get_json(f"/mcp/progress/{prompt_id}")
        except ComfyError:
            return {}
        if isinstance(data, dict):
            return data.get("progress") or {}
        return {}

    # ------------------------------------------------------- ComfyUI 官方只读

    async def object_info(self) -> Dict[str, Any]:
        """全量节点定义（约 1.9 MB / 1200+ 节点），只用于本地建索引。"""
        return await self.get_json("/object_info")

    async def system_stats(self) -> Dict[str, Any]:
        return await self.get_json("/system_stats")

    async def raw_logs(self) -> bytes:
        """终端日志原文。失败诊断包要靠它给出"这次跑起来之后"的输出。"""
        return await self.get_bytes("/internal/logs/raw")

    async def model_folders(self) -> List[str]:
        """``/models`` —— ComfyUI 认得的所有模型目录名（含空的）。

        0.3.0 以后才有这个端点，老版本会 404；调用方按"拿不到"处理。
        """
        data = await self.get_json("/models")
        if not isinstance(data, list):
            return []
        return [str(item) for item in data]

    async def models_in(self, folder: str) -> List[str]:
        data = await self.get_json(f"/models/{folder}")
        if not isinstance(data, list):
            return []
        return [str(item) for item in data]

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


class WaitTimeout(ComfyError):
    """等结果超时。任务本身通常还在跑，所以带上 prompt_id 好让模型接着查。"""

    def __init__(self, prompt_id: str, waited: float, status: str = "") -> None:
        self.prompt_id = prompt_id
        self.waited = waited
        self.status = status
        message = (
            f"等了 {waited:.0f} 秒还没出结果（prompt_id={prompt_id}）。"
            f"任务大概率还在跑：用 comfy_wait(prompt_id=\"{prompt_id}\") 继续等，"
            "或用 comfy_result 看一眼中间状态；**不要重新提交**，否则会白算一遍。"
        )
        if status:
            message += f" 最后一次看到的队列状态：{status}。"
        super().__init__(message)


async def wait_for_result(
    client: ComfyClient,
    prompt_id: str,
    timeout: float,
    interval: float = 1.0,
    on_tick: Optional[Any] = None,
) -> Dict[str, Any]:
    """轮询 history 直到完成。

    ``on_tick(elapsed, status_text)`` 可选，用来把「还在跑」这件事回传给客户端
    （MCP 进度通知 / stderr 日志），长视频生成时尤其需要。
    """
    started = time.time()
    deadline = started + timeout
    last_status = ""
    while time.time() < deadline:
        entry = await client.history(prompt_id)
        if entry:
            parsed = parse_history_outputs(entry)
            if parsed["completed"] or parsed["error"]:
                return parsed
        if on_tick is not None:
            try:
                last_status = await _queue_hint(client, prompt_id)
                await on_tick(time.time() - started, last_status)
            except Exception:  # noqa: BLE001 - 进度只是锦上添花，不能影响主流程
                pass
        await asyncio.sleep(interval)
    raise WaitTimeout(prompt_id, time.time() - started, last_status)


async def _queue_hint(client: ComfyClient, prompt_id: str) -> str:
    """一句话描述这个任务在队列里的处境。"""
    try:
        data = await client.queue_status()
    except ComfyError:
        return ""
    running = data.get("queue_running") or []
    pending = data.get("queue_pending") or []
    if any(
        isinstance(item, (list, tuple)) and len(item) > 1 and item[1] == prompt_id
        for item in running
    ):
        return "正在执行"
    for index, item in enumerate(pending):
        if isinstance(item, (list, tuple)) and len(item) > 1 and item[1] == prompt_id:
            return f"排队中，前面还有 {index} 个任务"
    return ""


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
            elif inline_budget > 0 and item["kind"] == "video" and config.video_poster:
                # 视频没法直接给模型看，截首帧内联回去，模型才能判断画面对不对
                poster = extract_video_poster(raw, item["filename"])
                if poster is not None:
                    inline.append(
                        types.ImageContent(
                            type="image",
                            data=base64.b64encode(poster).decode("ascii"),
                            mimeType="image/jpeg",
                        )
                    )
                    inline_budget -= 1
                    record["poster_inlined"] = True
                else:
                    # 别静默：抽不到首帧时告诉用户为什么，否则会以为功能没做
                    record["poster_error"] = (
                        "没抽出视频首帧封面（没找到可用的 ffmpeg，"
                        "或 ffmpeg 是个跑不起来的占位符）。"
                        "装上 ffmpeg 并确保 `ffmpeg -version` 能跑，就会自动带上预览图。"
                    )

        enriched.append(record)

    return enriched, inline


def _ffmpeg_candidates() -> List[str]:
    """列出可能可用的 ffmpeg 路径，好的排前面。

    为什么要扫 PATH 而不是只用 ``shutil.which``：Windows 上 WinGet / Microsoft Store
    安装的 ffmpeg 会在 ``Links\\ffmpeg.EXE`` 放一个 **0 字节的 app-alias 占位符**，
    它只在 cmd/PowerShell 里能被解析，直接 CreateProcess 会抛
    ``OSError: [WinError 193] 不是有效的 Win32 应用程序``。``shutil.which`` 恰好会
    把这个占位符当答案返回，于是抽帧永远「静默失败」。这里把 0 字节的跳过，
    再多给几个真实安装路径做兜底。
    """
    seen: List[str] = []

    def add(path: Optional[str]) -> None:
        if path and path not in seen:
            seen.append(path)

    add(shutil.which("ffmpeg"))
    for directory in (os.environ.get("PATH") or "").split(os.pathsep):
        if not directory:
            continue
        for name in ("ffmpeg.exe", "ffmpeg"):
            candidate = os.path.join(directory, name)
            if os.path.isfile(candidate):
                add(candidate)
    # WinGet 包目录里真正的 exe（Links 只是壳）
    local = os.environ.get("LOCALAPPDATA") or ""
    if local:
        packages = os.path.join(local, "Microsoft", "WinGet", "Packages")
        if os.path.isdir(packages):
            for root, _dirs, files in os.walk(packages):
                if "ffmpeg.exe" in files and os.sep + "bin" in root:
                    add(os.path.join(root, "ffmpeg.exe"))

    usable: List[str] = []
    for path in seen:
        try:
            if os.path.getsize(path) == 0:  # app-alias 占位符，跑不起来
                continue
        except OSError:
            continue
        usable.append(path)
    # 全是被跳过的坏候选时，也别直接判死，让调用方自己去试
    return usable or seen


def extract_video_poster(raw: bytes, filename: str) -> Optional[bytes]:
    """用 ffmpeg 抽一帧当封面。抽不到就返回 None（不影响主流程）。"""
    candidates = _ffmpeg_candidates()
    if not candidates:
        return None
    suffix = os.path.splitext(filename or "")[1].lower() or ".mp4"
    tmp_dir = tempfile.mkdtemp(prefix="comfy_mcp_poster_")
    src = os.path.join(tmp_dir, "in" + suffix)
    dst = os.path.join(tmp_dir, "poster.jpg")
    try:
        with open(src, "wb") as handle:
            handle.write(raw)
        for ffmpeg in candidates:
            try:
                proc = subprocess.run(  # noqa: S603 - 参数固定，无用户可控 shell
                    [
                        ffmpeg,
                        "-y",
                        "-loglevel",
                        "error",
                        "-i",
                        src,
                        "-frames:v",
                        "1",
                        "-vf",
                        "scale='min(768,iw)':-2",
                        dst,
                    ],
                    capture_output=True,
                    timeout=90,
                )
            except (OSError, subprocess.SubprocessError):
                # WinError 193 / 占位符 / 超时：换下一个候选
                continue
            if proc.returncode == 0 and os.path.isfile(dst):
                with open(dst, "rb") as handle:
                    return handle.read()
        return None
    except Exception:  # noqa: BLE001
        return None
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)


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
            if item.get("poster_inlined"):
                bits.append("（已内联首帧预览）")
            lines.append("  ".join(bits))
            lines.append(f"    在线查看: {item['view_url']}")
            if item.get("poster_error"):
                lines.append(f"    ⚠️ {item['poster_error']}")
    for note in notes:
        lines.append(f"ℹ️ {note}")
    if result.get("status") and result["status"] not in ("success",):
        lines.append(f"状态: {result['status']}")
    return "\n".join(lines)


# --------------------------------------------------- 动态编排（agent 自建图）
#
# 这一节把"agent 自己连一张图、跑起来、只看它关心的那几个节点"做成闭环：
#
#   comfy_node_catalog / comfy_node_schema  → 当字典查（/object_info 1.9MB，不能通读）
#   comfy_validate_graph                    → 提交前把所有端点验一遍
#   comfy_run_graph                         → 提交 → 每秒进度 → 探针回传 → 失败诊断包
#
# 图一律用 API 格式（``{node_id: {class_type, inputs}}``）。好处是"端点连上了吗"
# 直接退化成"inputs 里那个 [id, slot] 指得到吗"，不需要再维护一套 links 数组。

_INDEX_CACHE: Dict[str, Any] = {"url": "", "ts": 0.0, "index": None}
_INDEX_TTL = 60.0
# 提交过的图按 prompt_id 留几份：超时后接着用 comfy_run_graph(prompt_id=...)
# 收尾时还得知道哪个节点是探针、label 叫什么。
_GRAPH_BY_PROMPT: Dict[str, Dict[str, Any]] = {}
_GRAPH_KEEP = 8
_LOG_LIMIT = 12000
PROBE_SUBDIR = "mcp_probes"
PROBE_NODE = "MCPProbe"
MANIFEST_NODE = "MCPWorkflowInput"

# 模型清单也缓存：/models 只给目录名，每个目录还得再问一次，四十来次请求
# 不该在每轮对话里重来。目录内容基本只在装模型时变，60 秒够用。
_MODEL_CACHE: Dict[str, Any] = {"url": "", "ts": 0.0, "folders": None}
_MODEL_TTL = 60.0


async def load_model_folders(
    client: ComfyClient, force: bool = False
) -> Optional[Dict[str, List[str]]]:
    """``{目录: [文件]}``。老版本 ComfyUI 没有 /models → 返回 None（不是错误）。"""
    url = client.config.comfy_url
    now = time.time()
    cached = _MODEL_CACHE.get("folders")
    if (
        cached is not None
        and not force
        and _MODEL_CACHE.get("url") == url
        and now - float(_MODEL_CACHE.get("ts") or 0) < _MODEL_TTL
    ):
        return cached

    try:
        names = await client.model_folders()
    except ComfyError as exc:
        logger.warning("[MCP] 取 /models 失败，模型清单退化为只看节点定义: %s", exc)
        _MODEL_CACHE.update({"url": url, "ts": now, "folders": None})
        return None
    if not names:
        return None

    folders: Dict[str, List[str]] = {}
    for name in names:
        try:
            folders[name] = await client.models_in(name)
        except ComfyError:
            folders[name] = []
    _MODEL_CACHE.update({"url": url, "ts": now, "folders": folders})
    logger.info(
        "[MCP] 模型清单已加载：%s 个目录 / %s 个文件",
        len(folders),
        sum(len(files) for files in folders.values()),
    )
    return folders


async def load_node_index(client: ComfyClient, force: bool = False) -> mcp_graph.NodeIndex:
    """拉一次 /object_info 建索引，缓存 60 秒。"""
    url = client.config.comfy_url
    now = time.time()
    cached = _INDEX_CACHE.get("index")
    if (
        cached is not None
        and not force
        and _INDEX_CACHE.get("url") == url
        and now - float(_INDEX_CACHE.get("ts") or 0) < _INDEX_TTL
    ):
        return cached

    info = await client.object_info()
    if not isinstance(info, dict) or not info:
        raise ComfyError(
            "ComfyUI 的 /object_info 是空的，没法查节点。"
            "通常意味着 ComfyUI 还没加载完自定义节点，稍等再试。"
        )
    index = mcp_graph.NodeIndex(info)
    _INDEX_CACHE.update({"url": url, "ts": now, "index": index})
    logger.info("[MCP] 节点目录已加载：%s 个节点", len(index))
    return index


async def take_log_mark(client: ComfyClient) -> Optional[Dict[str, Any]]:
    """记下提交前日志的长度和最后一行，用来切出"这次跑起来之后"的增量。"""
    try:
        raw = await client.raw_logs()
    except ComfyError as exc:
        logger.debug("[MCP] 取日志失败，诊断包会退化: %s", exc)
        return None
    clean = mcp_graph.strip_ansi(raw.decode("utf-8", "replace"))
    lines = [line for line in clean.splitlines() if line.strip()]
    return {"bytes": len(clean), "tail": lines[-1] if lines else ""}


def _remember_graph(prompt_id: str, graph: Dict[str, Any]) -> None:
    _GRAPH_BY_PROMPT[prompt_id] = graph
    if len(_GRAPH_BY_PROMPT) > _GRAPH_KEEP:
        for stale in list(_GRAPH_BY_PROMPT)[: len(_GRAPH_BY_PROMPT) - _GRAPH_KEEP]:
            _GRAPH_BY_PROMPT.pop(stale, None)


def describe_progress(
    snapshot: Dict[str, Any],
    graph: Dict[str, Any],
    elapsed: float,
    queue_hint: str = "",
) -> str:
    """把进度快照压成一行给模型看的话。"""
    bits = [f"已等 {elapsed:.0f} 秒"]
    node_id = snapshot.get("node")
    if node_id is not None:
        node = graph.get(str(node_id)) or {}
        class_name = str(node.get("class_type") or "")
        piece = f"节点 {node_id}"
        if class_name:
            piece += f" {class_name}"
        value, total = snapshot.get("value"), snapshot.get("max")
        if isinstance(value, int) and isinstance(total, int) and total > 0:
            piece += f" {value}/{total}（{value * 100 // total}%）"
        bits.append(piece)
    elif queue_hint:
        bits.append(queue_hint)
    if snapshot.get("finished"):
        bits.append("收尾中")
    return " · ".join(bits)


def collect_probe_results(
    graph: Dict[str, Any], entry: Dict[str, Any]
) -> Tuple[List[Dict[str, Any]], set]:
    """从 history 里挑出探针节点的产出。

    返回 ``(探针结果列表, 属于探针的文件名集合)`` —— 后者用来把探针快照从
    "正式产物"里摘出去，免得 agent 把中间态当成最终视频。
    """
    probes: List[Dict[str, Any]] = []
    probe_files: set = set()
    outputs = entry.get("outputs") or {}
    if not isinstance(outputs, dict):
        return probes, probe_files

    for node_id, payload in outputs.items():
        node = graph.get(str(node_id)) or {}
        if str(node.get("class_type") or "") != PROBE_NODE:
            continue
        if not isinstance(payload, dict):
            continue
        label = str((node.get("inputs") or {}).get("label") or f"probe_{node_id}")
        texts = [item for item in (payload.get("text") or []) if isinstance(item, str)]
        images = []
        for item in payload.get("images") or []:
            if not isinstance(item, dict) or not item.get("filename"):
                continue
            images.append(
                {
                    "filename": item["filename"],
                    "subfolder": item.get("subfolder", ""),
                    "type": item.get("type", "output"),
                }
            )
            probe_files.add(item["filename"])
        probes.append(
            {"node_id": str(node_id), "label": label, "text": texts, "images": images}
        )
    return probes, probe_files


def _missing_input_hints(errors: List[str]) -> List[str]:
    """从错误里凑几条"接下来该干什么"，比只念错误有用。"""
    hints: List[str] = []
    joined = "\n".join(errors)
    if "不在可选项里" in joined or "这个模型文件" in joined:
        hints.append(
            "枚举值不对：用 comfy_node_schema 看该字段的 options；"
            "模型文件用 comfy_list_models(query=..., kind=...) 查真实文件名；"
            "图片文件用 comfy_list_input_images 确认真实名字。"
        )
    if "这个节点" in joined:
        hints.append("节点名不存在：先 comfy_node_catalog(query=...) 搜一下正确名字。")
    if "必填输入没连也没给值" in joined:
        hints.append(
            "必填输入没接：要么连一条线（[来源节点ID, 输出序号]），"
            "要么写进 intentional_empty 明确声明留空。"
        )
    if "环" in joined:
        hints.append("图里有环：ComfyUI 是 DAG，采样器输出不能再喂回它自己的输入。")
    if not hints:
        hints.append("按上面的错误逐条改；改完再调一次 comfy_validate_graph 确认。")
    return hints


def format_validation(report: Dict[str, Any], title: str = "图校验没通过") -> str:
    errors = report.get("errors") or []
    total = report.get("errors_total") or len(errors)
    lines = [f"{title}（{total} 个错误）"]
    if total > len(errors):
        lines.append(f"  （只显示前 {len(errors)} 条，修完这些再看剩下的）")
    for item in errors:
        lines.append(f"  · {item}")
    for item in report.get("warnings") or []:
        lines.append(f"  ⚠️ {item}")
    for item in report.get("infos") or []:
        lines.append(f"  ℹ️ {item}")
    stats = report.get("stats") or {}
    if stats:
        lines.append(
            f"统计：{stats.get('nodes')} 节点 / {stats.get('links')} 连线 / "
            f"{stats.get('classes')} 种节点类型"
        )
    for hint in _missing_input_hints(errors):
        lines.append(f"👉 {hint}")
    return "\n".join(lines)


def graph_needs_manifest(graph: Dict[str, Any], tool_name: str, description: str) -> bool:
    """给裸 API 图补一个 MCPWorkflowInput，存下来才真的是一个工具。"""
    for node in graph.values():
        if isinstance(node, dict) and node.get("class_type") == MANIFEST_NODE:
            inputs = node.setdefault("inputs", {})
            inputs["tool_name"] = tool_name
            if description:
                inputs["description"] = description
            return False
    numeric = [int(key) for key in graph if str(key).isdigit()]
    new_id = str(max(numeric) + 1) if numeric else "1"
    graph[new_id] = {
        "class_type": MANIFEST_NODE,
        "inputs": {
            "tool_name": tool_name,
            "description": description or f"由 agent 编排的工作流 {tool_name}",
            "output_kind": "auto",
            "enabled": True,
        },
    }
    return True


async def build_diagnosis(
    client: ComfyClient,
    prompt_id: str,
    graph: Dict[str, Any],
    error: Optional[Dict[str, Any]],
    elapsed: float,
    mark: Optional[Dict[str, Any]],
) -> Dict[str, Any]:
    """失败诊断包：报错原文 + 本次日志增量 + 版本/环境/显卡 + 图快照。"""
    env: Dict[str, Any] = {}
    try:
        env = mcp_graph.summarize_env(await client.system_stats())
    except ComfyError as exc:
        env = {"error": f"取 /system_stats 失败: {exc}"}

    logs = ""
    try:
        raw = (await client.raw_logs()).decode("utf-8", "replace")
        logs = mcp_graph.log_delta(mark, raw)
    except ComfyError as exc:
        logs = f"（取不到日志: {exc}）"
    if len(logs) > _LOG_LIMIT:
        logs = f"…（只保留最后 {_LOG_LIMIT} 字符）\n" + logs[-_LOG_LIMIT:]

    return {
        "prompt_id": prompt_id,
        "elapsed_seconds": round(elapsed, 1),
        "error": error,
        "env": env,
        "logs": logs.strip(),
        "graph": {
            "nodes": len(graph),
            "summary": {
                node_id: {
                    "class_type": (node or {}).get("class_type"),
                    "inputs": (node or {}).get("inputs"),
                }
                for node_id, node in list(graph.items())[:60]
            },
        },
    }


async def run_graph_tool(
    client: ComfyClient,
    config: Config,
    graph: Optional[Dict[str, Any]],
    intentional_empty: Sequence[str] = (),
    wait: bool = True,
    timeout: Optional[float] = None,
    force: bool = False,
    prompt_id: str = "",
    save_as: str = "",
    tool_name: str = "",
    description: str = "",
    overwrite: bool = False,
    on_tick: Optional[Any] = None,
    interval: float = 1.0,
) -> List[types.ContentBlock]:
    """跑一张 agent 自己连的图。"""
    started = time.time()

    # ---------- 0. 续等一个已提交的图（超时后接着收尾，绝不再提交一次）
    resuming = bool(prompt_id)
    if resuming and not graph:
        graph = _GRAPH_BY_PROMPT.get(prompt_id)
        if graph is None:
            return _text(
                f"没有 prompt_id={prompt_id} 的图记录（本进程没提交过它）。"
                "用 comfy_wait / comfy_result 接着查，但那两个接口拿不到探针文本。"
            )
    if not isinstance(graph, dict) or not graph:
        raise ComfyError("graph 是空的：至少要给一个 {节点ID: {class_type, inputs}} 的图。")

    # ---------- 1. 校验（续等时也跑一遍，纯粹为了拿 stats 和提示）
    index = await load_node_index(client)
    report = mcp_graph.validate_graph(graph, index, intentional_empty)
    if not report["ok"] and not force:
        raise ComfyError(format_validation(report))

    nodes = mcp_graph.normalize_api_graph(graph)
    # "这次到底用了什么"先算出来：模型版本 / seed / 步数 / 提示词 / 时长，
    # 成功要看（对账），失败更要看（是不是模型选错了）。
    params_report = mcp_graph.graph_params(nodes, index)

    saved_note = ""
    if not resuming:
        # ---------- 2. 存成工具（可选）
        if save_as or tool_name:
            saved = json.loads(json.dumps(graph))
            stored_name = save_as or tool_name
            added = graph_needs_manifest(saved, tool_name or save_as, description)
            try:
                data = await client.register_workflow(
                    {"workflow": saved, "name": stored_name, "overwrite": overwrite}
                )
                saved_note = (
                    f"已存成工作流 '{data.get('workflow')}'"
                    + (
                        f"，MCP 工具名 {mcp_tool_name(data.get('tool_name') or tool_name, config.tool_prefix)}"
                        if data.get("tool_name")
                        else ""
                    )
                    + ("（自动补了 MCPWorkflowInput 节点）" if added else "")
                )
            except ComfyError as exc:
                saved_note = f"⚠️ 存成工具失败: {exc}"

        # ---------- 3. 提交
        mark = await take_log_mark(client)
        queued = await client.queue_prompt(nodes, client_id=f"mcp-graph-{os.getpid()}")
        prompt_id = str(queued.get("prompt_id") or "")
        if not prompt_id:
            raise ComfyError(f"入队后没拿到 prompt_id，ComfyUI 返回: {queued}")
        _remember_graph(prompt_id, nodes)

        # 提交那一刻的队列校验错误（ComfyUI 会在入队时就拒掉明显错误的图）
        if queued.get("node_errors"):
            detail = _format_comfy_error("/prompt", 400, queued)
            raise ComfyError(
                f"ComfyUI 在入队阶段就拒了这张图（prompt_id={prompt_id}）: {detail}"
            )

        if not wait:
            model_line = mcp_graph.format_params(params_report, param_limit=8)
            return _text(
                f"已提交（prompt_id={prompt_id}，{len(nodes)} 节点）。\n"
                f"用 comfy_run_graph(prompt_id=\"{prompt_id}\") 接着等，能拿到探针文本；"
                "或用 comfy_wait / comfy_result（这两条只有产物，没有探针文本）。"
                + ("\n" + "\n".join(model_line) if model_line else "")
                + (f"\n{saved_note}" if saved_note else "")
            )
    else:
        # 续等：只要重新记一下日志水位，别的都不做
        mark = await take_log_mark(client)

    # ---------- 4. 等结果，每秒报一次进度
    limit = timeout if timeout is not None else config.timeout
    deadline = time.time() + limit
    head_notes: List[str] = []
    if report.get("infos"):
        head_notes.extend(report["infos"])
    for warn in report.get("warnings") or []:
        head_notes.append(warn)

    entry: Optional[Dict[str, Any]] = None
    parsed: Dict[str, Any] = {}
    snapshot: Dict[str, Any] = {}
    queue_hint = ""
    while True:
        entry = await client.history(prompt_id)
        if entry:
            parsed = parse_history_outputs(entry)
            if parsed["completed"] or parsed["error"]:
                break
        if time.time() >= deadline:
            break
        try:
            snapshot = await client.progress(prompt_id)
            if on_tick is not None and not snapshot:
                queue_hint = await _queue_hint(client, prompt_id)
        except ComfyError:
            snapshot = {}
        if on_tick is not None:
            try:
                await on_tick(
                    time.time() - started,
                    describe_progress(snapshot, nodes, time.time() - started, queue_hint),
                    interval,
                )
            except Exception:  # noqa: BLE001 - 进度失败不影响主流程
                pass
        await asyncio.sleep(max(0.05, min(interval, deadline - time.time())))

    elapsed = time.time() - started

    # ---------- 4a. 超时：任务还在跑，别重提交
    if not entry or not (parsed.get("completed") or parsed.get("error")):
        return _text(
            f"⏳ 还在跑（已等 {elapsed:.0f} 秒，prompt_id={prompt_id}）。\n"
            f"当前：{describe_progress(snapshot, nodes, elapsed, queue_hint)}。\n"
            f"接着调 comfy_run_graph(prompt_id=\"{prompt_id}\") 继续等（能拿到探针），"
            "不要重新提交，否则会白算一遍。"
        )

    probes, probe_files = collect_probe_results(nodes, entry or {})

    # ---------- 4b. 失败：原样吐终端信息 + 本次日志 + 环境
    if parsed.get("error"):
        diagnosis = await build_diagnosis(
            client,
            prompt_id,
            nodes,
            mcp_graph.extract_error((entry or {}).get("status")) or {"message": parsed["error"]},
            elapsed,
            mark,
        )
        env = diagnosis.get("env") or {}
        gpu = ", ".join(
            f"{item.get('name')} {item.get('vram_total_gb')}GB"
            for item in env.get("gpu") or []
            if item.get("name")
        )
        lines = [
            f"图执行失败（{elapsed:.1f} 秒，prompt_id={prompt_id}）",
            "",
            f"报错：{parsed['error']}",
        ]
        err = diagnosis.get("error") or {}
        if err.get("node_id") or err.get("exception_type"):
            lines.append(
                f"出错节点：{err.get('node_id')}（{err.get('node_type')}）"
                f" {err.get('exception_type')}"
            )
        if err.get("traceback"):
            lines.append("")
            lines.append("Traceback（ComfyUI 原样输出）：")
            lines.extend(f"  {row}" for row in err["traceback"])
        param_lines = mcp_graph.format_params(params_report, param_limit=10)
        if param_lines:
            lines.append("")
            lines.append("这次用的参数（先确认模型/尺寸/时长是不是你要的）：")
            lines.extend(f"  {row}" for row in param_lines)
        lines.append("")
        lines.append(
            f"环境：ComfyUI {env.get('comfyui_version')} · Python {env.get('python')} · "
            f"PyTorch {env.get('pytorch')}" + (f" · GPU {gpu}" if gpu else "")
        )
        if env.get("argv"):
            lines.append(f"启动参数：{' '.join(str(x) for x in env['argv'])}")
        lines.append("")
        lines.append("本次生成期间的 ComfyUI 日志：")
        lines.append(diagnosis.get("logs") or "（没有新增日志）")
        # 走错误响应：客户端会标红，模型也一定会看到；内容一字不少地带上。
        raise ComfyError("\n".join(lines))

    # ---------- 5. 成功：探针 + 产物
    main_artifacts = [
        item for item in parsed["artifacts"] if item.get("filename") not in probe_files
    ]
    probe_artifacts = [
        item for item in parsed["artifacts"] if item.get("filename") in probe_files
    ]
    artifacts, inline = await collect_artifacts(client, config, prompt_id, main_artifacts)
    probe_files_info, _probe_inline = await collect_artifacts(
        client, config, prompt_id, probe_artifacts
    )
    by_name = {item["filename"]: item for item in probe_files_info}

    blocks: List[types.ContentBlock] = []
    text_lines = [
        f"✅ 图跑完了（{elapsed:.1f} 秒，prompt_id={prompt_id}）",
        f"图：{len(nodes)} 节点 / {report['stats'].get('links')} 连线 / "
        f"输出节点 {report['stats'].get('output_nodes')}",
    ]
    for note in head_notes:
        text_lines.append(f"ℹ️ {note}")
    if saved_note:
        text_lines.append(f"💾 {saved_note}")

    param_lines = mcp_graph.format_params(params_report)
    if param_lines:
        text_lines.append("")
        text_lines.append("本次参数：")
        text_lines.extend(f"  {row}" for row in param_lines)

    if probes:
        text_lines.append("")
        text_lines.append(f"探针返回（{len(probes)} 个）：")
        for probe in probes:
            text_lines.append(f"  ◆ [{probe['label']}] 节点 {probe['node_id']}")
            for chunk in probe["text"]:
                for row in chunk.splitlines():
                    text_lines.append(f"      {row}")
            for image in probe["images"]:
                record = by_name.get(image["filename"]) or {}
                where = record.get("local_path") or record.get("view_url") or ""
                text_lines.append(f"      快照: {image['filename']} {where}")
    else:
        text_lines.append("ℹ️ 这张图没有 MCPProbe 探针节点，所以只回产物。")

    text_lines.append("")
    if artifacts:
        text_lines.append(
            summarize_run(f"图（{prompt_id}）", prompt_id, parsed, artifacts, [], elapsed)
        )
    elif probes:
        text_lines.append(
            "ℹ️ 这张图没有 SaveImage / SaveVideo 这类产物节点，产物只有上面的探针快照。"
        )
    else:
        text_lines.append(
            summarize_run(f"图（{prompt_id}）", prompt_id, parsed, artifacts, [], elapsed)
        )
    blocks.append(types.TextContent(type="text", text="\n".join(text_lines)))
    blocks.extend(inline)
    return blocks


async def run_workflow_tool(
    client: ComfyClient,
    config: Config,
    entry: Dict[str, Any],
    arguments: Dict[str, Any],
    tool_label: str,
    overrides: Optional[Dict[str, Any]] = None,
    wait: bool = True,
    timeout: Optional[float] = None,
    on_tick: Optional[Any] = None,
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
                    f"用 comfy_wait(prompt_id=\"{prompt_id}\") 等它跑完并取产物，"
                    "或用 comfy_result 只看中间状态。"
                ),
            )
        ]

    try:
        result = await wait_for_result(
            client,
            prompt_id,
            timeout if timeout is not None else config.timeout,
            on_tick=on_tick,
        )
    except WaitTimeout as exc:
        # 超时不等于失败：任务还在 GPU 上跑，重提交会白算一遍，所以这里返回正常结果。
        return [
            types.TextContent(
                type="text",
                text=(
                    f"⏳ {tool_label} 还在跑（已等 {exc.waited:.0f} 秒，prompt_id={prompt_id}）。"
                    f"{('当前状态：' + exc.status + '。') if exc.status else ''}\n"
                    f"接着用 comfy_wait(prompt_id=\"{prompt_id}\") 等结果，"
                    "不要重新提交。"
                ),
            )
        ]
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
        name="comfy_wait",
        description=(
            "阻塞等待一个已提交任务并取回产物。视频这类几分钟才出结果的任务，"
            "先用 wait=false 提交、再反复调本工具长等，比一次性默认等待更稳。"
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "prompt_id": {"type": "string", "description": "comfy_run/workflow 工具返回的任务 id。"},
                "timeout": {
                    "type": "number",
                    "description": "本次最长等待秒数，默认取 COMFY_MCP_TIMEOUT（900）。",
                },
            },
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
    # ------------------------------------------------ 动态编排（当字典查节点）
    types.Tool(
        name="comfy_node_catalog",
        description=(
            "【节点字典·查】列出/搜索 ComfyUI 能用的节点。ComfyUI 有 1200+ 节点，"
            "不要试图一次读全，按需查：\n"
            "· 想找做某件事的节点 → query='upscale'\n"
            "· 已有一个输出，想找谁能吃它 → accepts='IMAGE'（我要把 IMAGE 喂给谁）\n"
            "· 想找谁能产出某个类型 → produces='LATENT'（谁能给我 LATENT）\n"
            "· 想按分类浏览 → category='sampling'\n"
            "每条只给摘要（输出类型 / 必须连线的输入 / 可填参数）。要看细节用 comfy_node_schema。"
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "按名字/显示名/分类/描述搜关键词。"},
                "accepts": {"type": "string", "description": "这个节点能接受什么输入类型，如 MODEL / IMAGE / LATENT。"},
                "produces": {"type": "string", "description": "这个节点能产出什么类型，如 IMAGE / LATENT / CONDITIONING。"},
                "category": {"type": "string", "description": "按分类前缀过滤，如 sampling / loaders。"},
                "limit": {"type": "integer", "description": "本页条数，默认 30，最多 200。", "default": 30},
                "offset": {"type": "integer", "description": "分页偏移。", "default": 0},
                "include_deprecated": {
                    "type": "boolean",
                    "description": "连已废弃的节点也列出来。",
                    "default": False,
                },
            },
            "additionalProperties": False,
        },
    ),
    types.Tool(
        name="comfy_node_schema",
        description=(
            "【节点字典·详】看一个节点的完整接口：每个输入的类型、是否能直接填值、"
            "默认值、枚举可选值，以及输出 slot 序号。连图前先看这个，"
            "尤其是 must_connect（这些不连就报错）和 outputs 的 index（连线要写 [id, index]）。"
        ),
        inputSchema={
            "type": "object",
            "properties": {"class": {"type": "string", "description": "节点类型名，如 KSampler。"}},
            "required": ["class"],
            "additionalProperties": False,
        },
    ),
    types.Tool(
        name="comfy_list_models",
        description=(
            "【模型清单】这台 ComfyUI 上装了哪些模型文件，按目录归好，并说明每个位置"
            "（unet_name / lora_name / vae_name / clip_name …）能填哪些文件、哪些节点在用它。\n"
            "连图前查一次：模型文件名差一个单词或后缀就跑不起来，不能猜。\n"
            "· 只看某一类 → kind='loras'\n"
            "· 找名字里带某个词的文件 → query='minimax'\n"
            "· 想确认某类模型有没有装 → include_empty=true（会列出空目录）\n"
            "注意：同一个文件可能被很多输入复用（lora_1_name…lora_50_name），所以按"
            "「用途」而不是按节点列。"
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "按文件名子串过滤，如 minimax / fp8 / qwen。"},
                "kind": {"type": "string", "description": "只看某个模型目录，如 loras / vae / diffusion_models / text_encoders。"},
                "include_empty": {
                    "type": "boolean",
                    "description": "把「这一整类都没装」的空目录也列出来，便于判断能不能做某类操作。",
                    "default": False,
                },
                "limit": {"type": "integer", "description": "每类最多列多少个文件名，默认 40。", "default": 40},
            },
            "additionalProperties": False,
        },
    ),
    types.Tool(
        name="comfy_validate_graph",
        description=(
            "【连图后必做】静态校验一张 API 格式的图，不提交、不占 GPU。检查："
            "节点是否存在、每条连线的引用和输出序号对不对、类型是否匹配、必填输入有没有漏、"
            "枚举值是否合法、有没有环、有没有分支接不到输出。"
            "必填输入确实要留空时写进 intentional_empty（如 '5.negative'），校验会放过它并记一条 info。"
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "graph": {
                    "type": "object",
                    "description": "{节点ID: {class_type, inputs}}。连线写成 inputs.foo=[\"3\", 0]。",
                    "additionalProperties": True,
                },
                "intentional_empty": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "声明「故意留空」的必填输入，格式 '节点ID.输入名'。",
                },
            },
            "required": ["graph"],
            "additionalProperties": False,
        },
    ),
    types.Tool(
        name="comfy_run_graph",
        description=(
            "【跑自己连的图】提交、等待、把报错和产物都带回来。行为：\n"
            "1) 先自动校验，不通过直接返回错误清单（force=true 可跳过）；\n"
            "2) 提交后每秒回一次进度（节点 + 步数百分比）；\n"
            "3) 图里放 MCPProbe 节点的，把这些节点当时的值原样带回来（文本 + 图像快照），"
            "适合「只看最终视频」「看这一步的 latent」这类需求；\n"
            "4) 失败时返回 ComfyUI 原始报错 + **本次生成期间**的终端日志 + 版本/显卡/启动参数。\n"
            "超时不会丢结果：拿 prompt_id 再调一次继续等（能拿到探针）。"
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "graph": {
                    "type": "object",
                    "description": "{节点ID: {class_type, inputs}}。也可传 JSON 字符串。",
                    "additionalProperties": True,
                },
                "prompt_id": {
                    "type": "string",
                    "description": "续等一个已提交的图（超时后用），此时不用再给 graph。",
                },
                "intentional_empty": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "声明「故意留空」的必填输入，格式 '节点ID.输入名'。",
                },
                "wait": {"type": "boolean", "description": "false 则提交完立刻返回 prompt_id。", "default": True},
                "timeout": {"type": "number", "description": "本次等待上限（秒），默认取 COMFY_MCP_TIMEOUT。"},
                "force": {"type": "boolean", "description": "校验不通过也强行提交（只建议调试用）。", "default": False},
                "save_as": {
                    "type": "string",
                    "description": "同时把这图存成 ComfyUI 上的工作流（名字），之后可直接复用。",
                },
                "tool_name": {
                    "type": "string",
                    "description": "存成工作流时顺便注册成 MCP 工具名；没给 MCPWorkflowInput 会自动补一个。",
                },
                "description": {"type": "string", "description": "工具的说明文字（给未来的模型看）。"},
                "overwrite": {"type": "boolean", "description": "同名工作流已存在时覆盖。", "default": False},
            },
            "additionalProperties": False,
        },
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


def _coerce_graph(raw: Any) -> Dict[str, Any]:
    """graph 参数容忍两种形态：真对象，或客户端把对象序列化成的字符串。"""
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise ComfyError(f"graph 不是合法 JSON: {exc}") from exc
    if not isinstance(raw, dict):
        raise ComfyError("graph 必须是 {节点ID: {class_type, inputs}} 形式的对象")
    return raw


def _as_list(raw: Any) -> List[str]:
    if not raw:
        return []
    if isinstance(raw, str):
        return [part.strip() for part in raw.split(",") if part.strip()]
    if isinstance(raw, (list, tuple)):
        return [str(item).strip() for item in raw if str(item).strip()]
    return []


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

    async def _session() -> Any:
        """拿到当前请求的 session。

        2.x 的 handler 直接收 ctx.session；1.x 走装饰器，handler 只收 (name, arguments)，
        只能从 request_context 里摸 —— 两条路都得走，否则 1.x 上进度通知会静默消失。
        """
        session = session_holder.get("session")
        if session is not None:
            return session
        try:
            return server_box["server"].request_context.session
        except Exception:  # noqa: BLE001 - 不在请求上下文里（或客户端太老）
            return None

    async def notify_tools_changed() -> None:
        session = await _session()
        if session is None:
            return
        try:
            await session.send_tool_list_changed()
        except Exception:  # noqa: BLE001
            pass  # 客户端不支持这个通知就算了，不影响功能

    # 长任务（视频几分钟起步）必须让客户端知道「还在跑」，否则用户只看到卡住。
    # total 用当前这次等待的上限：语义是「已等 62 / 最多等 900 秒」，进度条才有意义；
    # 纯 elapsed 配 None 的话大多数客户端只显示转圈，看不出还剩多久。
    tick_state = {"last": 0.0, "limit": config.timeout}

    async def _report_progress(elapsed: float, total: Optional[float], message: str) -> None:
        """把进度发给客户端。两代 SDK 的接口不一样，这里都兜住。

        * mcp 2.x：``ServerSession.report_progress(progress, total, message)``
        * mcp 1.x：``ServerSession`` **没有** report_progress，得自己带
          progressToken 调 ``send_progress_notification``；token 在请求上下文里。
        """
        session = await _session()
        if session is None:
            logger.debug("[MCP] 拿不到 session，进度通知跳过")
            return
        reporter = getattr(session, "report_progress", None)
        try:
            if reporter is not None:
                await reporter(elapsed, total, message)
                return
            token = None
            request_id = None
            try:
                ctx = server_box["server"].request_context
                meta = getattr(ctx, "meta", None)
                token = getattr(meta, "progressToken", None) if meta else None
                request_id = getattr(ctx, "request_id", None)
            except Exception:  # noqa: BLE001 - 不在请求上下文里
                token = None
            if token is None:  # 客户端没要进度，静默跳过
                return
            await session.send_progress_notification(
                progress_token=token,
                progress=elapsed,
                total=total,
                message=message,
                related_request_id=request_id,
            )
        except Exception as exc:  # noqa: BLE001 - 客户端没开进度提示就算了
            logger.debug("[MCP] 进度通知没发出去: %s", exc)

    async def progress_tick(elapsed: float, status: str, min_interval: float = 5.0) -> None:
        # 默认 5 秒一次就够了；动态编排那条路会传 1.0（"每秒返回进度"）。
        if elapsed - tick_state["last"] < min_interval:
            return
        tick_state["last"] = elapsed
        limit = tick_state["limit"] or 0.0
        message = f"已等待 {elapsed:.0f} 秒"
        if limit:
            message += f" / 上限 {limit:.0f} 秒"
        if status:
            message += f" · {status}"
        logger.info("[MCP] %s", message)
        await _report_progress(elapsed, limit or None, message)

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

        if name == "comfy_wait":
            prompt_id = str(args["prompt_id"])
            limit = float(args["timeout"]) if args.get("timeout") else config.timeout
            tick_state["limit"] = limit
            try:
                parsed = await wait_for_result(
                    client, prompt_id, limit, on_tick=progress_tick
                )
            except WaitTimeout as exc:
                return _text(
                    f"⏳ 仍在执行（已等 {exc.waited:.0f} 秒，prompt_id={prompt_id}）。"
                    f"{('当前状态：' + exc.status + '。') if exc.status else ''}"
                    "继续调 comfy_wait 或稍后用 comfy_result 取结果。"
                )
            if parsed.get("error"):
                raise ComfyError(f"任务失败: {parsed['error']}")
            artifacts, inline_blocks = await collect_artifacts(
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
            blocks.extend(inline_blocks)
            return blocks

        if name == "comfy_node_catalog":
            index = await load_node_index(client)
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
            head = {
                "匹配总数": page["total"],
                "本页": f"{page['offset'] + 1}-{page['offset'] + shown}（共 {shown} 条）",
            }
            if page["total"] > page["offset"] + shown:
                head["翻页"] = f"用 offset={page['offset'] + shown} 看下一页"
            if not page["nodes"]:
                head["建议"] = (
                    "没匹配到。换个关键词，或用 produces/accepts 按类型找；"
                    "这个 ComfyUI 一共装了 %d 个节点。" % len(index)
                )
            return _text({**head, "nodes": page["nodes"]})

        if name == "comfy_node_schema":
            index = await load_node_index(client)
            try:
                schema = index.schema(str(args["class"]))
            except KeyError as exc:
                raise ComfyError(str(exc).strip("\"'")) from exc
            return _text(schema)

        if name == "comfy_list_models":
            index = await load_node_index(client)
            folders = await load_model_folders(client)
            report = mcp_graph.model_inventory(
                index,
                folders,
                query=str(args.get("query") or ""),
                kind=str(args.get("kind") or ""),
                include_empty=bool(args.get("include_empty")),
                limit=max(1, min(int(args.get("limit") or 40), 200)),
            )
            head: Dict[str, Any] = {}
            if folders is None:
                head["来源"] = (
                    "只读到节点定义（这台 ComfyUI 没有 /models 端点），"
                    "下面按「哪个输入能填什么文件」列，目录名是推断出来的。"
                )
            else:
                head["来源"] = (
                    f"ComfyUI /models：{len(folders)} 个目录 / "
                    f"{sum(len(v) for v in folders.values())} 个文件"
                )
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
            return _text({**head, **report})

        if name == "comfy_validate_graph":
            graph = _coerce_graph(args.get("graph"))
            index = await load_node_index(client)
            report = mcp_graph.validate_graph(
                graph, index, _as_list(args.get("intentional_empty"))
            )
            if report["ok"]:
                stats = report["stats"]
                text = [
                    f"✅ 校验通过：{stats.get('nodes')} 节点 / {stats.get('links')} 连线 / "
                    f"{stats.get('classes')} 种节点"
                    f"，输出节点 {stats.get('output_nodes')}",
                ]
                models = stats.get("models") or {}
                if models:
                    text.append(
                        "会加载的模型："
                        + " · ".join(
                            f"{kind}={path}"
                            for kind, files in models.items()
                            for path in files
                        )
                    )
                text.append("调 comfy_run_graph 提交（同一个 graph 直接传过去就行）。")
                for item in report["warnings"]:
                    text.append(f"⚠️ {item}")
                for item in report["infos"]:
                    text.append(f"ℹ️ {item}")
                return _text("\n".join(text))
            raise ComfyError(format_validation(report))

        if name == "comfy_run_graph":
            graph = _coerce_graph(args.get("graph")) if args.get("graph") else None
            limit = float(args["timeout"]) if args.get("timeout") else config.timeout
            tick_state["limit"] = limit
            return await run_graph_tool(
                client,
                config,
                graph,
                intentional_empty=_as_list(args.get("intentional_empty")),
                wait=args.get("wait", True) is not False,
                timeout=limit,
                force=bool(args.get("force")),
                prompt_id=str(args.get("prompt_id") or ""),
                save_as=str(args.get("save_as") or ""),
                tool_name=str(args.get("tool_name") or ""),
                description=str(args.get("description") or ""),
                overwrite=bool(args.get("overwrite")),
                on_tick=progress_tick,
            )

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
            tick_state["limit"] = (
                float(args["timeout"]) if args.get("timeout") else config.timeout
            )
            return await run_workflow_tool(
                client,
                config,
                entry,
                dict(args.get("inputs") or {}),
                tool_label=f"工作流 {workflow_ref}",
                overrides=dict(args.get("overrides") or {}),
                wait=args.get("wait", True) is not False,
                timeout=float(args["timeout"]) if args.get("timeout") else None,
                on_tick=progress_tick,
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

        tick_state["limit"] = config.timeout
        return await run_workflow_tool(
            client, config, entry, args, tool_label=f"工具 {name}", on_tick=progress_tick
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
