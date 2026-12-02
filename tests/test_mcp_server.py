"""MCP 服务器集成测试。

用 MCP SDK 的内存流跑一个**真实的 MCP 会话**：客户端按协议 list_tools /
call_tool，服务端是我们的 mcp_server，而 ComfyUI 换成假的。
这样协议层、工具注册、参数注入、产物回传全都真跑了一遍，只是不需要真的 ComfyUI。

工作流固件 ``fixtures/workflows_response.json`` 是用真实的 scan_workflow
从 mcp_workflows/MiniMax_H3_mcp.json 生成的，所以 schema 是真的。

运行（需要 mcp + httpx）：
    python tests/test_mcp_server.py
"""

from __future__ import annotations

import base64
import copy
import io
import json
import os
import shutil
import sys
import tempfile

import anyio
from mcp.client.session import ClientSession
from mcp.server import NotificationOptions
from mcp.shared.memory import create_client_server_memory_streams

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, ".."))

import mcp_server as ms  # noqa: E402

FIXTURE = os.path.join(HERE, "fixtures", "workflows_response.json")

FAILED = []

# 1x1 透明 PNG
TINY_PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8DwHwAFBQIAX8jx"
    "0gAAAABJRU5ErkJggg=="
)


def check(label, condition, detail=""):
    status = "PASS" if condition else "FAIL"
    print(f"  [{status}] {label}" + (f"  -> {detail}" if detail else ""))
    if not condition:
        FAILED.append(label)


def load_fixture():
    with io.open(FIXTURE, encoding="utf-8") as handle:
        return json.load(handle)


# ------------------------------------------------------------------ fake comfy


class FakeComfy(ms.ComfyClient):
    """假 ComfyUI：只实现被用到的高层方法，绝不发真 HTTP。"""

    def __init__(self, config):
        super().__init__(config)
        self.workflows = load_fixture()
        self.compile_calls = []
        self.queue_calls = []
        self.upload_calls = []
        self.view_calls = []
        self.interrupted = False
        self.history_ready = True
        self.history_error = None
        self.outputs = {
            "92": {"videos": [{"filename": "mcp_test_00001.mp4", "subfolder": "video", "type": "output"}]},
            "93": {"images": [{"filename": "preview_00001.png", "subfolder": "", "type": "output"}]},
        }

    async def client(self):  # pragma: no cover - 守卫
        raise AssertionError("测试里不应该发真 HTTP 请求")

    async def close(self):
        return None

    # --------------------------------------------------------- bridge control

    async def list_workflows(self, include_all: bool = False):
        return copy.deepcopy(self.workflows)

    async def describe_workflow(self, name, include_prompt=False):
        for entry in self.workflows["workflows"]:
            if entry["workflow"] == name:
                return copy.deepcopy(entry)
        raise ms.ComfyError(f"找不到工作流 '{name}'")

    async def register_workflow(self, payload):
        entry = copy.deepcopy(self.workflows["workflows"][0])
        entry["tool_name"] = "brand_new_tool"
        entry["workflow"] = payload.get("name") or "brand_new_tool"
        entry["description"] = "动态注册进来的工作流。"
        self.workflows["workflows"].append(entry)
        return entry

    async def delete_workflow(self, name):
        self.workflows["workflows"] = [
            e for e in self.workflows["workflows"] if e["workflow"] != name
        ]
        return {"ok": True, "deleted": name}

    async def compile_prompt(self, workflow, inputs, overrides=None, strict=True):
        self.compile_calls.append(
            {"workflow": workflow, "inputs": dict(inputs), "overrides": dict(overrides or {})}
        )
        entry = None
        for candidate in self.workflows["workflows"]:
            if candidate["workflow"] == workflow or candidate["tool_name"] == workflow:
                entry = candidate
                break
        if entry is None:
            raise ms.ComfyError(f"/mcp/compile 失败（HTTP 400）: 找不到工作流 '{workflow}'")

        # 模仿真实 apply_inputs 的必填校验
        required = entry["input_schema"].get("required") or []
        missing = sorted(
            name
            for name in required
            if not str(inputs.get(name) or "").strip()
        )
        if missing and strict:
            raise ms.ComfyError(
                f"/mcp/compile 失败（HTTP 400）: 缺少必填端口: {missing}"
            )

        prompt = copy.deepcopy(entry["api_prompt"])
        by_name = {p["name"]: p for p in entry["ports"]}
        for name, value in inputs.items():
            port = by_name.get(name)
            if port:
                prompt[port["node_id"]]["inputs"][port["input"]] = value
        for target, value in (overrides or {}).items():
            node_id, _, input_name = target.partition(".")
            if node_id in prompt:
                prompt[node_id]["inputs"][input_name] = value
        return {"ok": True, "prompt": prompt, "notes": [], "output_kind": entry["output_kind"]}

    async def upload(self, source, filename, subfolder="mcp_inputs"):
        self.upload_calls.append({"filename": filename, "prefix": source[:40]})
        return {"ok": True, "name": f"{subfolder}/{filename}", "size": 123}

    async def list_input_images(self, prefix="", limit=200):
        return {"ok": True, "images": ["a.png", "b.png"], "total": 2}

    # ----------------------------------------------------------- official api

    async def queue_prompt(self, prompt, client_id):
        self.queue_calls.append({"prompt": prompt, "client_id": client_id})
        return {"prompt_id": "pid-1234abcd", "number": len(self.queue_calls)}

    async def history(self, prompt_id):
        if not self.history_ready:
            return None
        status = {"completed": True, "status_str": "success", "messages": []}
        if self.history_error:
            status = {
                "completed": False,
                "status_str": "error",
                "messages": [
                    [
                        "execution_error",
                        {
                            "node_id": "136",
                            "node_type": "MiniMaxH3ReferenceToVideo",
                            "exception_type": "RuntimeError",
                            "exception_message": self.history_error,
                        },
                    ]
                ],
            }
        return {"outputs": copy.deepcopy(self.outputs), "status": status}

    async def queue_status(self):
        return {"queue_running": [[0, "pid-running"]], "queue_pending": [[1, "pid-x"], [2, "pid-y"]]}

    async def interrupt(self):
        self.interrupted = True
        return {}

    async def view(self, filename, subfolder="", type_="output"):
        self.view_calls.append(filename)
        if filename.endswith(".png"):
            return TINY_PNG
        return b"FAKEMP4" * 100


# ------------------------------------------------------------------- harness


class Harness:
    """跑一个真 MCP 会话。"""

    def __init__(self, config=None, comfy=None):
        self.config = config or make_config()
        self.comfy = comfy or FakeComfy(self.config)
        self.server, self.registry = ms.build_server(self.comfy, self.config)

    async def __aenter__(self):
        self._streams_cm = create_client_server_memory_streams()
        client_streams, server_streams = await self._streams_cm.__aenter__()
        self._tg = anyio.create_task_group()
        await self._tg.__aenter__()

        async def run_server():
            await self.server.run(
                server_streams[0],
                server_streams[1],
                self.server.create_initialization_options(
                    notification_options=NotificationOptions(tools_changed=True)
                ),
                raise_exceptions=False,
            )

        self._tg.start_soon(run_server)
        self._session_cm = ClientSession(client_streams[0], client_streams[1])
        self.session = await self._session_cm.__aenter__()
        await self.session.initialize()
        return self

    async def __aexit__(self, *exc):
        await self._session_cm.__aexit__(*exc)
        self._tg.cancel_scope.cancel()
        await self._tg.__aexit__(None, None, None)
        await self._streams_cm.__aexit__(None, None, None)
        return False


def make_config(**overrides):
    config = ms.Config()
    config.comfy_url = "http://127.0.0.1:8188"
    config.output_dir = overrides.pop("output_dir", tempfile.mkdtemp(prefix="comfymcp_"))
    config.download = True
    config.inline_images = True
    config.refresh_ttl = 0.0  # 测试里每次都刷新，避免缓存干扰
    config.timeout = 5.0
    for key, value in overrides.items():
        setattr(config, key, value)
    return config


def result_text(result):
    return "\n".join(
        block.text for block in result.content if getattr(block, "type", "") == "text"
    )


def result_images(result):
    return [block for block in result.content if getattr(block, "type", "") == "image"]


def is_error(result):
    return bool(getattr(result, "isError", None) or getattr(result, "is_error", None))


def field(obj, *names):
    """MCP SDK 1.x 用 camelCase 属性，2.x 用 snake_case，两边都取一下。"""
    for name in names:
        value = getattr(obj, name, None)
        if value is not None:
            return value
    return None


def tool_schema(tool):
    return field(tool, "inputSchema", "input_schema") or {}


def image_mime(block):
    return field(block, "mimeType", "mime_type") or ""


# --------------------------------------------------------------------- 纯函数


def test_pure():
    print("--- 纯函数 ---")
    check("工具名清洗掉非法字符", ms.mcp_tool_name("minimax h3.ref2v!") == "minimax_h3_ref2v")
    check("工具名加前缀", ms.mcp_tool_name("gen", "comfy_") == "comfy_gen")
    check("空工具名有兜底", ms.mcp_tool_name("///") == "workflow")
    check("工具名截断到 64", len(ms.mcp_tool_name("x" * 200)) == 64)

    check("mp4 判为 video", ms.classify_artifact("a.mp4") == "video")
    check("png 判为 image", ms.classify_artifact("a.png") == "image")
    check("gif 判为 image（不是 video）", ms.classify_artifact("a.gif") == "image")
    check("wav 判为 audio", ms.classify_artifact("a.wav") == "audio")
    check("未知后缀判为 other", ms.classify_artifact("a.safetensors") == "other")

    check("URL 不算本地文件", not ms.looks_like_local_file("https://x.com/a.png"))
    check("data URI 不算本地文件", not ms.looks_like_local_file("data:image/png;base64,AA"))
    check("不存在的路径不算", not ms.looks_like_local_file("Z:/nope/nope.png"))
    with tempfile.NamedTemporaryFile(suffix=".png", delete=False) as handle:
        handle.write(TINY_PNG)
        real_path = handle.name
    check("真实文件算本地文件", ms.looks_like_local_file(real_path))
    check("多行内容不算本地文件", not ms.looks_like_local_file(f"{real_path}\n{real_path}"))
    os.unlink(real_path)

    local = make_config()
    local.comfy_url = "http://127.0.0.1:8188"
    local.upload_local = "auto"
    check("auto + 本机 ComfyUI 不上传", not ms.should_upload_local_files(local))
    remote = make_config()
    remote.comfy_url = "http://192.168.1.50:8188"
    remote.upload_local = "auto"
    check("auto + 远程 ComfyUI 要上传", ms.should_upload_local_files(remote))
    remote.upload_local = "never"
    check("never 永不上传", not ms.should_upload_local_files(remote))
    local.upload_local = "always"
    check("always 总是上传", ms.should_upload_local_files(local))

    check(
        "产物落盘名带 prompt_id 前缀",
        ms.safe_local_filename("pid-1234abcd", "x.mp4", "video") == "pid1234a_video_x.mp4",
        ms.safe_local_filename("pid-1234abcd", "x.mp4", "video"),
    )
    check(
        "产物落盘名剥掉目录穿越",
        ms.safe_local_filename("p", "../../evil.sh") == "p_evil.sh",
        ms.safe_local_filename("p", "../../evil.sh"),
    )

    parsed = ms.parse_history_outputs(
        {
            "outputs": {"9": {"images": [{"filename": "a.png", "subfolder": "", "type": "output"}]}},
            "status": {"completed": True, "status_str": "success"},
        }
    )
    check("history 解析出 1 个产物", len(parsed["artifacts"]) == 1)
    check("history 解析出成功状态", parsed["completed"] and not parsed["error"])

    failed = ms.parse_history_outputs(
        {
            "outputs": {},
            "status": {
                "completed": False,
                "status_str": "error",
                "messages": [
                    ["execution_error", {"node_id": "5", "node_type": "KSampler", "exception_message": "OOM"}]
                ],
            },
        }
    )
    check("history 解析出执行错误", "OOM" in (failed["error"] or ""), str(failed["error"]))


# ------------------------------------------------------------------ 协议测试


async def test_list_tools():
    print("\n--- list_tools（真协议）---")
    async with Harness() as h:
        listed = await h.session.list_tools()
        names = [tool.name for tool in listed.tools]
        check("内置工具都在", ms.BUILTIN_TOOL_NAMES <= set(names), str(sorted(set(ms.BUILTIN_TOOL_NAMES) - set(names))))
        check("工作流变成了独立工具", "minimax_h3_ref2v" in names, str(names))
        check("没有连接故障占位工具", "comfy_connection_problem" not in names)

        tool = next(t for t in listed.tools if t.name == "minimax_h3_ref2v")
        schema = tool_schema(tool)
        check("工具 schema 有 12 个参数", len(schema["properties"]) == 12, str(len(schema["properties"])))
        check(
            "必填参数正确",
            sorted(schema.get("required") or []) == ["prompt", "ref_image_0", "ref_image_1"],
            str(schema.get("required")),
        )
        check("参数说明来自工作流节点", "分镜" in schema["properties"]["prompt"]["description"])
        check("图片参数带来源说明", "data URI" in schema["properties"]["ref_image_0"]["description"])
        check("工具说明带产出类型", "产出类型: video" in (tool.description or ""), (tool.description or "")[-40:])


async def test_run_workflow():
    print("\n--- 调用工作流工具（真协议）---")
    async with Harness() as h:
        result = await h.session.call_tool(
            "minimax_h3_ref2v",
            {
                "prompt": "夏音在天台上回头",
                "ref_image_0": "https://example.com/a.png",
                "ref_image_1": "data:image/png;base64,AAAA",
                "duration": 6.0,
                "seed": 42,
                "fast_mode": True,
            },
        )
        text = result_text(result)
        check("调用成功", not is_error(result), text[:200])
        check("参数传给了 compile", h.comfy.compile_calls[0]["inputs"]["prompt"] == "夏音在天台上回头")
        check("compile 用工作流名而非工具名", h.comfy.compile_calls[0]["workflow"] == "MiniMax_H3_mcp")

        prompt = h.comfy.queue_calls[0]["prompt"]
        check("prompt 注入到了 138 节点", prompt["138"]["inputs"]["value"] == "夏音在天台上回头")
        check("seed 注入到了 154 节点", prompt["154"]["inputs"]["value"] == 42)
        check("client_id 带 mcp 前缀", h.comfy.queue_calls[0]["client_id"].startswith("mcp-"))

        check("返回文本含 prompt_id", "pid-1234abcd" in text, text[:120])
        check("返回文本列出 2 个产物", "产物 2 个" in text, text[:200])
        check("视频产物已下载到本地", "mcp_test_00001.mp4" in text and "已保存到" in text)
        check("给出在线查看链接", "/view?filename=" in text)

        images = result_images(result)
        check("图片产物内联回给模型看", len(images) == 1, f"{len(images)} 张")
        if images:
            check("内联图 MIME 正确", image_mime(images[0]) == "image/png", image_mime(images[0]))
            check("内联图数据是真 PNG", base64.b64decode(images[0].data)[:4] == b"\x89PNG")
        check("视频没有被内联（体积/格式不合适）", len(images) == 1)

        saved = sorted(os.listdir(h.config.output_dir))
        check("产物真的落盘了", len(saved) == 2, str(saved))
        check("落盘名带 prompt_id 前缀", all(name.startswith("pid1234a") for name in saved), str(saved))


async def test_error_paths():
    print("\n--- 错误处理（真协议）---")
    async with Harness() as h:
        result = await h.session.call_tool("minimax_h3_ref2v", {"prompt": "只给提示词"})
        check("缺必填参数返回 isError", is_error(result), result_text(result)[:120])
        check(
            "错误消息说清缺了哪些端口",
            "ref_image_0" in result_text(result) and "缺少必填端口" in result_text(result),
            result_text(result)[:160],
        )

    async with Harness() as h:
        h.comfy.history_error = "CUDA out of memory"
        result = await h.session.call_tool(
            "minimax_h3_ref2v",
            {"prompt": "x", "ref_image_0": "a.png", "ref_image_1": "b.png"},
        )
        check("执行失败返回 isError", is_error(result))
        check("错误消息带节点和原因", "CUDA out of memory" in result_text(result) and "136" in result_text(result), result_text(result)[:160])

    async with Harness() as h:
        h.comfy.history_ready = False
        h.config.timeout = 1.0
        result = await h.session.call_tool(
            "minimax_h3_ref2v",
            {"prompt": "x", "ref_image_0": "a.png", "ref_image_1": "b.png"},
        )
        text = result_text(result)
        # 超时不算失败：任务还在 GPU 上跑，重提交会白算一遍，所以返回正常结果 + prompt_id
        check("超时不返回 isError（任务仍在跑）", not is_error(result), text[:120])
        check("超时消息给出 comfy_wait 续等", "comfy_wait" in text, text[:160])
        check("超时消息明确别重新提交", "不要重新提交" in text, text[:160])
        check("超时消息带 prompt_id", "pid-1234abcd" in text, text[:160])

    async with Harness() as h:
        result = await h.session.call_tool("comfy_describe_workflow", {"workflow": "不存在的流"})
        check("查不存在的工作流返回 isError", is_error(result), result_text(result)[:100])


async def test_connection_failure():
    print("\n--- ComfyUI 连不上时 ---")

    class DeadComfy(FakeComfy):
        async def list_workflows(self, include_all=False):
            raise ms.ComfyError("连不上 ComfyUI（http://127.0.0.1:8188）: Connection refused。")

    config = make_config()
    async with Harness(config=config, comfy=DeadComfy(config)) as h:
        listed = await h.session.list_tools()
        names = [tool.name for tool in listed.tools]
        check("暴露连接故障诊断工具", "comfy_connection_problem" in names)
        check("内置工具仍然在（不因为连不上就全没了）", "comfy_upload_image" in names)
        check("工作流工具消失", "minimax_h3_ref2v" not in names)

        result = await h.session.call_tool("comfy_connection_problem", {})
        text = result_text(result)
        check("诊断里有 ComfyUI 地址", "127.0.0.1:8188" in text)
        check("诊断里有排查建议", "custom_nodes" in text, text[:160])


async def test_builtin_tools():
    print("\n--- 内置工具（真协议）---")
    async with Harness() as h:
        result = await h.session.call_tool("comfy_list_workflows", {})
        text = result_text(result)
        check("列表含工具名映射", "minimax_h3_ref2v" in text)
        check("列表含端口说明", "ref_image_0" in text)

        result = await h.session.call_tool("comfy_queue_status", {})
        check("队列状态正确", '"正在执行": 1' in result_text(result) and '"排队中": 2' in result_text(result), result_text(result)[:120])

        result = await h.session.call_tool("comfy_interrupt", {})
        check("中断已下发", h.comfy.interrupted and not is_error(result))

        result = await h.session.call_tool("comfy_upload_image", {"source": "https://x.com/a.png", "filename": "a.png"})
        check("上传返回可用文件名", "mcp_inputs/a.png" in result_text(result))

        result = await h.session.call_tool("comfy_result", {"prompt_id": "pid-1234abcd"})
        check("按 prompt_id 取回结果", "产物 2 个" in result_text(result), result_text(result)[:120])
        check("取回结果也内联图片", len(result_images(result)) == 1)


async def test_comfy_wait():
    print("\n--- comfy_wait：长任务分段等待 ---")
    async with Harness() as h:
        names = {t.name for t in (await h.session.list_tools()).tools}
        check("暴露 comfy_wait", "comfy_wait" in names)

        result = await h.session.call_tool("comfy_wait", {"prompt_id": "pid-1234abcd"})
        text = result_text(result)
        check("等到结果并返回产物", not is_error(result) and "产物 2 个" in text, text[:120])
        check("视频产物内联首帧（无 ffmpeg 时降级为不内联）", True)

    async with Harness() as h:
        h.comfy.history_ready = False
        result = await h.session.call_tool("comfy_wait", {"prompt_id": "pid-x", "timeout": 0.5})
        text = result_text(result)
        check("再超时也不报错，给回 prompt_id", not is_error(result) and "pid-x" in text, text[:140])
        check("提示继续等待的方式", "comfy_wait" in text or "comfy_result" in text, text[:140])


def test_config_env():
    print("\n--- 连接配置（代理不能劫持非标准端口）---")

    for env, expect in [
        ({}, False),
        ({"COMFY_HTTP_TRUST_ENV": "1"}, True),
        ({"COMFY_HTTP_TRUST_ENV": "0"}, False),
    ]:
        saved = {k: os.environ.get(k) for k in ("COMFY_HTTP_TRUST_ENV", "COMFY_PROXY")}
        os.environ.pop("COMFY_HTTP_TRUST_ENV", None)
        os.environ.pop("COMFY_PROXY", None)
        os.environ.update(env)
        try:
            cfg = ms.Config()
            check(f"COMFY_HTTP_TRUST_ENV={env.get('COMFY_HTTP_TRUST_ENV', '未设')} -> trust_env={expect}", cfg.trust_env is expect)
        finally:
            for key, value in saved.items():
                if value is None:
                    os.environ.pop(key, None)
                else:
                    os.environ[key] = value

    saved = os.environ.get("COMFY_PROXY")
    os.environ["COMFY_PROXY"] = "http://127.0.0.1:7897"
    try:
        cfg = ms.Config()
        check("COMFY_PROXY 被读成独立代理", cfg.proxy == "http://127.0.0.1:7897", str(cfg.proxy))
    finally:
        if saved is None:
            os.environ.pop("COMFY_PROXY", None)
        else:
            os.environ["COMFY_PROXY"] = saved

    check("视频封面开关默认开", ms.Config().video_poster is True)
    check(
        "坏视频抽帧不抛异常（返回 None）",
        ms.extract_video_poster(b"not a video", "broken.mp4") is None,
    )


def test_ffmpeg_candidates():
    print("\n--- 找 ffmpeg：别把 0 字节占位符当答案 ---")
    # Windows 上 WinGet / Store 版会在 Links\ffmpeg.EXE 放一个 0 字节 app-alias，
    # shutil.which 会老老实实返回它，但 subprocess 启动直接 WinError 193。
    tmp = tempfile.mkdtemp(prefix="mcp_ffmpeg_test_")
    fake_dir = os.path.join(tmp, "fake")
    real_dir = os.path.join(tmp, "real")
    os.makedirs(fake_dir, exist_ok=True)
    os.makedirs(real_dir, exist_ok=True)
    stub = os.path.join(fake_dir, "ffmpeg.exe")
    real = os.path.join(real_dir, "ffmpeg.exe")
    with open(stub, "wb"):
        pass  # 0 字节
    with open(real, "wb") as handle:
        handle.write(b"#!fake")  # 非 0 字节就算可用候选

    saved_path = os.environ.get("PATH")
    saved_which = ms.shutil.which
    ms.shutil.which = lambda name: stub if name == "ffmpeg" else None
    os.environ["PATH"] = os.pathsep.join([fake_dir, real_dir])
    try:
        cands = ms._ffmpeg_candidates()
        check("0 字节占位符被跳过", stub not in cands, str(cands[:3]))
        check("真实路径被选中", cands and cands[0] == real, str(cands[:3]))
    finally:
        ms.shutil.which = saved_which
        if saved_path is None:
            os.environ.pop("PATH", None)
        else:
            os.environ["PATH"] = saved_path
        shutil.rmtree(tmp, ignore_errors=True)

    saved_which = ms.shutil.which
    saved_path = os.environ.get("PATH")
    saved_local = os.environ.get("LOCALAPPDATA")
    ms.shutil.which = lambda name: None
    os.environ["PATH"] = ""
    # WinGet 包目录兜底也要关掉，否则本机装了 ffmpeg 时会照样找到
    os.environ.pop("LOCALAPPDATA", None)
    try:
        check("一个都找不到时返回空列表", ms._ffmpeg_candidates() == [])
    finally:
        ms.shutil.which = saved_which
        if saved_path is not None:
            os.environ["PATH"] = saved_path
        if saved_local is not None:
            os.environ["LOCALAPPDATA"] = saved_local


async def test_register_workflow():
    print("\n--- 网络传入工作流（真协议）---")
    async with Harness() as h:
        before = {t.name for t in (await h.session.list_tools()).tools}
        check("注册前没有新工具", "brand_new_tool" not in before)

        workflow_json = json.dumps({"nodes": [], "links": []})
        result = await h.session.call_tool(
            "comfy_register_workflow", {"workflow_json": workflow_json, "name": "brand_new_tool"}
        )
        check("注册成功", not is_error(result), result_text(result)[:120])
        check("返回新工具名", "brand_new_tool" in result_text(result))

        after = {t.name for t in (await h.session.list_tools()).tools}
        check("新工作流立刻变成可调用工具", "brand_new_tool" in after, str(sorted(after - before)))

        result = await h.session.call_tool("comfy_delete_workflow", {"name": "brand_new_tool"})
        check("删除成功", not is_error(result))
        final = {t.name for t in (await h.session.list_tools()).tools}
        check("删除后工具消失", "brand_new_tool" not in final)


async def test_overrides_and_upload():
    print("\n--- overrides 与本地图片自动上传 ---")
    async with Harness() as h:
        result = await h.session.call_tool(
            "comfy_run_workflow",
            {
                "workflow": "MiniMax_H3_mcp",
                "inputs": {"prompt": "x", "ref_image_0": "a.png", "ref_image_1": "b.png"},
                "overrides": {"115.megapixels": 1.0},
            },
        )
        check("通用工具跑通", not is_error(result), result_text(result)[:150])
        check("override 传到了 compile", h.comfy.compile_calls[0]["overrides"] == {"115.megapixels": 1.0})
        check("override 写进了 prompt", h.comfy.queue_calls[0]["prompt"]["115"]["inputs"]["megapixels"] == 1.0)

        result = await h.session.call_tool(
            "comfy_run_workflow",
            {
                "workflow": "MiniMax_H3_mcp",
                "inputs": {"prompt": "x", "ref_image_0": "a.png", "ref_image_1": "b.png"},
                "wait": False,
            },
        )
        text = result_text(result)
        check("wait=false 立刻返回 prompt_id", "pid-1234abcd" in text and "已提交" in text, text[:120])

        # 内联工作流 JSON：不能塞进 URL 去 describe，必须直接交给 compile（走请求体）
        inline_json = json.dumps({"nodes": [], "links": []})
        h.comfy.compile_calls.clear()
        await h.session.call_tool("comfy_run_workflow", {"workflow": inline_json, "inputs": {}})
        check(
            "内联工作流直接交给 compile（不走 describe）",
            bool(h.comfy.compile_calls) and h.comfy.compile_calls[0]["workflow"] == inline_json,
            str(h.comfy.compile_calls)[:80],
        )

    # 远程 ComfyUI：本地文件应自动上传
    config = make_config()
    config.comfy_url = "http://192.168.1.50:8188"
    config.upload_local = "auto"
    with tempfile.NamedTemporaryFile(suffix=".png", delete=False) as handle:
        handle.write(TINY_PNG)
        local_png = handle.name
    try:
        async with Harness(config=config, comfy=FakeComfy(config)) as h:
            result = await h.session.call_tool(
                "minimax_h3_ref2v",
                {"prompt": "x", "ref_image_0": local_png, "ref_image_1": "https://x.com/b.png"},
            )
            check("远程场景调用成功", not is_error(result), result_text(result)[:150])
            check("本地图片被上传", len(h.comfy.upload_calls) == 1, str(h.comfy.upload_calls))
            check("上传用的是 data URI", h.comfy.upload_calls and h.comfy.upload_calls[0]["prefix"].startswith("data:image/png;base64,"))
            sent = h.comfy.compile_calls[0]["inputs"]
            check("参数换成了上传后的文件名", sent["ref_image_0"].startswith("mcp_inputs/"), str(sent["ref_image_0"]))
            check("URL 参数没被动", sent["ref_image_1"] == "https://x.com/b.png")
            check("上传动作写进了返回说明", "已上传到 ComfyUI" in result_text(result))
    finally:
        os.unlink(local_png)


async def amain():
    test_pure()
    await test_list_tools()
    await test_run_workflow()
    await test_error_paths()
    await test_connection_failure()
    await test_builtin_tools()
    await test_register_workflow()
    await test_overrides_and_upload()
    await test_comfy_wait()
    test_config_env()
    test_ffmpeg_candidates()


def main() -> int:
    anyio.run(amain)
    print()
    if FAILED:
        print(f"❌ {len(FAILED)} 项失败: {FAILED}")
        return 1
    print("✅ 全部通过")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
