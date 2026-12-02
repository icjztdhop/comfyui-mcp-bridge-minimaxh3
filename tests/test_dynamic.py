"""动态编排链路测试：查字典 → 校验 → 跑图 → 探针回传 → 失败诊断包。

跑的是**真 MCP 会话**（内存流），只有 ComfyUI 是假的 —— 所以工具注册、
参数解析、进度、产物下载都真跑了一遍。

运行（需要 mcp + httpx）：
    python tests/test_dynamic.py
"""

from __future__ import annotations

import copy
import json
import os
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, ".."))
sys.path.insert(0, HERE)

try:
    import anyio
    import httpx  # noqa: F401
    from mcp.client.session import ClientSession
    from mcp.server import NotificationOptions
    from mcp.shared.memory import create_client_server_memory_streams
except ModuleNotFoundError as exc:  # pragma: no cover - 只装插件的人没有 mcp
    print(f"跳过：缺少依赖（{exc.name}）。装上 mcp 和 httpx 再跑。")
    sys.exit(0)

import mcp_graph  # noqa: E402
import mcp_server as ms  # noqa: E402
from test_graph import FAKE_INFO, good_graph  # noqa: E402

FAILED = []

# 1x1 透明 PNG
TINY_PNG = bytes.fromhex(
    "89504e470d0a1a0a0000000d49484452000000010000000108060000001f15c4"
    "890000000d4944415478da63f8cf00000003000100b5b3b7b90000000049454e44ae426082"
)

PROBE_TEXT = '{\n  "type": "IMAGE",\n  "shape": [1, 512, 512, 3]\n}'


def check(label, condition, detail=""):
    status = "PASS" if condition else "FAIL"
    print(f"  [{status}] {label}" + (f"  -> {detail}" if detail else ""))
    if not condition:
        FAILED.append(label)


# ------------------------------------------------------------------ fake comfy


class FakeGraphComfy(ms.ComfyClient):
    """只实现动态编排用到的那些方法。"""

    def __init__(self, config):
        super().__init__(config)
        self.queued = []
        self.registered = []
        self.error = None
        self.history_ready = True
        self.logs_before = "boot: ComfyUI 启动完成\n"
        self.logs_after = False
        self.submitted = False  # 提交之后才会有新的终端输出
        self.prompt_id = "pid-graph-01"
        self.no_models_endpoint = False  # 模拟老版本 ComfyUI 没有 /models

    async def client(self):  # pragma: no cover
        raise AssertionError("测试里不该发真 HTTP")

    async def close(self):
        return None

    async def object_info(self):
        return copy.deepcopy(FAKE_INFO)

    async def list_workflows(self, include_all=False):
        # 注册表刷新要用；这里只关心动态编排，工作流列表给空的
        return {"workflows": [], "problems": []}

    async def system_stats(self):
        return {
            "system": {
                "os": "posix",
                "ram_total": 64 * 1024**3,
                "comfyui_version": "0.33.0",
                "python_version": "3.10.14 (main, Jun 4 2026)",
                "pytorch_version": "2.13.0+cu130",
                "argv": ["main.py", "--port", "8188", "--highvram"],
            },
            "devices": [{"name": "NVIDIA L20", "vram_total": 46 * 1024**3, "vram_free": 20 * 1024**3}],
        }

    async def raw_logs(self):
        # 关键时序：提交前读一次（记水位），跑完再读一次（取增量）
        text = self.logs_before
        if self.submitted and self.logs_after:
            text += "Prompt executed in 12.3 seconds\n!!! Exception: CUDA out of memory\n"
        return text.encode("utf-8")

    async def progress(self, prompt_id):
        return {"node": "5", "value": 8, "max": 20, "finished": False}

    async def model_folders(self):
        if self.no_models_endpoint:
            raise ms.ComfyError("GET /models 返回 HTTP 404: {\"error\": \"not found\"}")
        return ["checkpoints", "loras", "vae"]

    async def models_in(self, folder):
        if folder == "checkpoints":
            return ["a.safetensors", "b.safetensors"]
        return []

    async def queue_prompt(self, prompt, client_id):
        self.submitted = True
        self.queued.append({"prompt": prompt, "client_id": client_id})
        return {"prompt_id": self.prompt_id, "number": len(self.queued)}

    async def history(self, prompt_id):
        if not self.history_ready:
            return None
        if self.error:
            return {
                "outputs": {},
                "status": {
                    "completed": False,
                    "status_str": "error",
                    "messages": [
                        ["execution_start", {"prompt_id": prompt_id}],
                        [
                            "execution_error",
                            {
                                "node_id": "5",
                                "node_type": "KSampler",
                                "exception_type": "torch.OutOfMemoryError",
                                "exception_message": self.error,
                                "traceback": ["File main.py, line 1", "  raise ..."],
                            },
                        ],
                    ],
                },
            }
        return {
            "outputs": {
                "7": {"images": [{"filename": "ok_00001_.png", "subfolder": "", "type": "output"}]},
                "8": {
                    "text": [PROBE_TEXT],
                    "images": [
                        {
                            "filename": "probe_final_00.png",
                            "subfolder": ms.PROBE_SUBDIR,
                            "type": "output",
                        }
                    ],
                },
            },
            "status": {"completed": True, "status_str": "success", "messages": []},
        }

    async def queue_status(self):
        return {"queue_running": [[0, self.prompt_id]], "queue_pending": []}

    async def view(self, filename, subfolder="", type_="output"):
        return TINY_PNG

    async def register_workflow(self, payload):
        self.registered.append(payload)
        return {
            "workflow": payload.get("name") or "graph_saved",
            "tool_name": "graph_saved",
            "ports": [],
        }


# ------------------------------------------------------------------- harness


def make_config(**overrides):
    config = ms.Config()
    config.comfy_url = "http://127.0.0.1:8188"
    config.output_dir = overrides.pop("output_dir", tempfile.mkdtemp(prefix="comfymcp_dyn_"))
    config.download = True
    config.inline_images = False  # 探针/产物下载路径要测，内联不用
    config.refresh_ttl = 0.0
    config.timeout = 5.0
    config.video_poster = False
    for key, value in overrides.items():
        setattr(config, key, value)
    return config


class Harness:
    def __init__(self, comfy=None, config=None):
        self.config = config or make_config()
        self.comfy = comfy or FakeGraphComfy(self.config)
        self.server, self.registry = ms.build_server(self.comfy, self.config)

    async def __aenter__(self):
        self._streams = create_client_server_memory_streams()
        client_streams, server_streams = await self._streams.__aenter__()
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
        await self._streams.__aexit__(None, None, None)
        return False

    async def call(self, name, **args):
        return await self.session.call_tool(name, args)


def text_of(result):
    return "\n".join(
        block.text for block in result.content if getattr(block, "type", "") == "text"
    )


def is_error(result):
    return bool(getattr(result, "isError", None) or getattr(result, "is_error", None))


def reset_caches():
    ms._INDEX_CACHE.update({"url": "", "ts": 0.0, "index": None})  # noqa: SLF001
    ms._GRAPH_BY_PROMPT.clear()  # noqa: SLF001
    ms._MODEL_CACHE.update({"url": "", "ts": 0.0, "folders": None})  # noqa: SLF001


def probed_graph():
    """在合法图上挂一个探针，模拟 agent"我要看最终画面"。"""
    graph = good_graph()
    graph["8"] = {
        "class_type": "MCPProbe",
        "inputs": {"label": "final", "value": ["6", 0], "max_images": 2},
    }
    return graph


# ---------------------------------------------------------------------- 用例


async def test_catalog():
    print("\n[1] 节点目录（当字典查）")
    reset_caches()
    async with Harness() as h:
        result = await h.call("comfy_node_catalog", query="ksampler")
        text = text_of(result)
        check("按名字查不报错", not is_error(result), text[:200])
        payload = json.loads(text)
        check("搜到 KSampler", [n["class"] for n in payload["nodes"]] == ["KSampler"], payload)
        check("摘要带输出类型", payload["nodes"][0]["outputs"] == ["LATENT"], payload["nodes"][0])
        check("摘要区分必须连线的输入", "model" in payload["nodes"][0]["requires"])

        payload = json.loads(text_of(await h.call("comfy_node_catalog", produces="IMAGE")))
        check("按产出类型查 IMAGE", [n["class"] for n in payload["nodes"]] == ["VAEDecode"], payload)

        payload = json.loads(text_of(await h.call("comfy_node_catalog", accepts="MODEL")))
        check(
            "按接受类型查 MODEL",
            sorted(n["class"] for n in payload["nodes"]) == ["AltSampler", "KSampler"],
            payload,
        )

        payload = json.loads(text_of(await h.call("comfy_node_catalog", limit=1)))
        check("分页给出总数", payload["匹配总数"] == len(FAKE_INFO) - 1, payload.get("匹配总数"))
        check("告诉怎么翻页", "offset" in (payload.get("翻页") or ""), payload.get("翻页"))

        payload = json.loads(text_of(await h.call("comfy_node_catalog", query="zzzz")))
        check("空结果给建议而不是报错", not payload["nodes"] and "建议" in payload, payload)


async def test_schema():
    print("\n[2] 节点详情")
    reset_caches()
    async with Harness() as h:
        payload = json.loads(text_of(await h.call("comfy_node_schema", **{"class": "KSampler"})))
        check(
            "must_connect 只列必须连线的",
            sorted(payload["must_connect"]) == ["latent_image", "model", "negative", "positive"],
            payload["must_connect"],
        )
        check("输出带 slot 序号", payload["outputs"][0] == {"index": 0, "type": "LATENT", "name": "LATENT", "is_list": False}, payload["outputs"])
        names = {item["name"]: item for item in payload["inputs"]}
        check("枚举字段给出可选值", names["sampler_name"]["options"] == ["euler", "dpmpp_2m"])

        result = await h.call("comfy_node_schema", **{"class": "KSamplr"})
        check("拼错名字是错误响应", is_error(result), text_of(result)[:120])
        check("拼错名字给出候选", "KSampler" in text_of(result), text_of(result)[:200])


async def test_validate():
    print("\n[3] 校验器")
    reset_caches()
    async with Harness() as h:
        result = await h.call("comfy_validate_graph", graph=good_graph())
        check("好图通过", not is_error(result), text_of(result)[:200])
        check("通过时给出下一步", "comfy_run_graph" in text_of(result))

        broken = good_graph()
        del broken["5"]["inputs"]["negative"]
        result = await h.call("comfy_validate_graph", graph=broken)
        check("坏图是错误响应", is_error(result))
        check("列出缺的输入", "negative" in text_of(result), text_of(result)[:400])
        check("给出改法提示", "intentional_empty" in text_of(result), text_of(result)[-200:])

        result = await h.call(
            "comfy_validate_graph", graph=broken, intentional_empty=["5.negative"]
        )
        check("声明留空后通过", not is_error(result), text_of(result)[:200])
        check("留空在提示里说明", "5.negative" in text_of(result), text_of(result))

        result = await h.call("comfy_validate_graph", graph="{不是JSON")
        check("非法 JSON 报错而不是崩溃", is_error(result), text_of(result)[:120])


async def test_run_with_probe():
    print("\n[4] 跑图 + 探针回传")
    reset_caches()
    config = make_config()
    comfy = FakeGraphComfy(config)
    async with Harness(comfy, config) as h:
        result = await h.call("comfy_run_graph", graph=probed_graph())
        text = text_of(result)
        check("跑图成功", not is_error(result), text[:300])
        check("报告耗时和 prompt_id", "prompt_id=pid-graph-01" in text, text[:200])
        check("探针被单独列出来", "探针返回（1 个）" in text, text)
        check("探针带 label", "◆ [final] 节点 8" in text, text)
        check("探针文本原样带回", "shape" in text, text)
        check("探针快照有本地路径", "probe_final_00.png" in text, text)
        check("正式产物只有 1 个（探针快照不算）", "产物 1 个" in text, text)
        check("没有把探针 png 当正式产物", "[image] probe_final_00.png" not in text, text)

        check("提交的是归一化后的图", "8" in comfy.queued[0]["prompt"], list(comfy.queued[0]["prompt"]))
        check("提交内容里没有 class 包装错误", comfy.queued[0]["prompt"]["8"]["class_type"] == "MCPProbe")

        # 探针快照真的落盘了吗
        saved = [
            os.path.join(config.output_dir, name)
            for name in os.listdir(config.output_dir)
        ]
        check("产物已下载到本地", any(name.endswith(".png") for name in saved), saved)


async def test_run_failure_diagnosis():
    print("\n[5] 失败诊断包")
    reset_caches()
    config = make_config()
    comfy = FakeGraphComfy(config)
    comfy.error = "CUDA out of memory. Tried to allocate 2.00 GiB"
    comfy.logs_after = True
    async with Harness(comfy, config) as h:
        result = await h.call("comfy_run_graph", graph=probed_graph())
        text = text_of(result)
        check("失败是错误响应", is_error(result), text[:200])
        check("原样带回报错", "CUDA out of memory" in text, text[:400])
        check("带出错节点", "5（KSampler）" in text, text[:500])
        check("带 traceback", "File main.py, line 1" in text, text)
        check("带本次日志", "Prompt executed in 12.3 seconds" in text, text)
        check("日志只含提交之后的（不含启动行）", "boot: ComfyUI 启动完成" not in text, text)
        check("带 ComfyUI 版本", "0.33.0" in text, text)
        check("带显卡", "NVIDIA L20" in text, text)
        check("带启动参数", "--highvram" in text, text)


async def test_timeout_then_resume():
    print("\n[6] 超时不丢、可续等")
    reset_caches()
    config = make_config()
    comfy = FakeGraphComfy(config)
    comfy.history_ready = False
    async with Harness(comfy, config) as h:
        result = await h.call("comfy_run_graph", graph=probed_graph(), timeout=0.15)
        text = text_of(result)
        check("超时不算失败", not is_error(result), text[:200])
        check("给出 prompt_id", "pid-graph-01" in text, text)
        check("明说不要重新提交", "不要重新提交" in text, text)
        check("带上当前进度", "8/20" in text, text)

        # 任务此时跑完了，用 prompt_id 续等要能拿到探针
        comfy.history_ready = True
        result = await h.call("comfy_run_graph", prompt_id="pid-graph-01")
        text = text_of(result)
        check("续等成功", not is_error(result), text[:200])
        check("续等也能拿探针", "◆ [final] 节点 8" in text, text)
        check("续等没有重复提交", len(comfy.queued) == 1, len(comfy.queued))

        result = await h.call("comfy_run_graph", prompt_id="从来没见过")
        check("未知 prompt_id 给出解释", "没有 prompt_id" in text_of(result), text_of(result)[:200])


async def test_save_as_tool():
    print("\n[7] 存成工具")
    reset_caches()
    config = make_config()
    comfy = FakeGraphComfy(config)
    async with Harness(comfy, config) as h:
        result = await h.call(
            "comfy_run_graph",
            graph=probed_graph(),
            save_as="graph_saved",
            tool_name="graph_saved",
            description="一张自己编的图",
        )
        check("跑图成功", not is_error(result), text_of(result)[:200])
        check("确实调了注册", len(comfy.registered) == 1, len(comfy.registered))
        stored = comfy.registered[0]["workflow"]
        check("自动补了 MCPWorkflowInput", "9" in stored, list(stored))
        check(
            "清单节点带工具名",
            stored["9"]["inputs"]["tool_name"] == "graph_saved",
            stored["9"],
        )
        check("原文里提示已存", "已存成工作流" in text_of(result), text_of(result)[-200:])


async def test_progress_line():
    print("\n[8] 进度文案")
    graph = probed_graph()
    line = ms.describe_progress({"node": "5", "value": 8, "max": 20}, graph, 31.4)
    check("带节点和百分比", "节点 5 KSampler 8/20（40%）" in line, line)
    check("带已等秒数", "已等 31 秒" in line, line)
    check(
        "没有节点时退回队列状态",
        "排队中，前面还有 2 个任务" in ms.describe_progress({}, graph, 5, "排队中，前面还有 2 个任务"),
    )

    probes, files = ms.collect_probe_results(
        graph,
        {
            "outputs": {
                "7": {"images": [{"filename": "ok.png"}]},
                "8": {"text": ["hi"], "images": [{"filename": "p.png", "subfolder": "mcp_probes"}]},
            }
        },
    )
    check("只认 MCPProbe 节点", len(probes) == 1 and probes[0]["node_id"] == "8", probes)
    check("探针文件被单独收集", files == {"p.png"}, files)


async def test_models():
    print("\n[9] 模型清单")
    reset_caches()
    config = make_config()
    comfy = FakeGraphComfy(config)
    async with Harness(comfy, config) as h:
        payload = json.loads(text_of(await h.call("comfy_list_models")))
        models = payload["模型"]
        check("按目录列出文件", models["checkpoints"]["files"] == ["a.safetensors", "b.safetensors"], payload)
        check("说清能填在哪", models["checkpoints"]["inputs"] == ["ckpt_name"], models["checkpoints"])
        check("说清哪些节点在用", models["checkpoints"]["nodes"] == ["CheckpointLoaderSimple"])
        check("报告数据来源", "/models" in payload["来源"], payload["来源"])
        check("空目录默认不列", "空目录（没装这类模型）" not in payload, list(payload))

        payload = json.loads(text_of(await h.call("comfy_list_models", include_empty=True)))
        check(
            "要看的时候能列空目录",
            payload.get("空目录（没装这类模型）") == ["loras", "vae"],
            payload.get("空目录（没装这类模型）"),
        )

        payload = json.loads(text_of(await h.call("comfy_list_models", query="b.safe")))
        check("按文件名过滤", payload["模型"]["checkpoints"]["files"] == ["b.safetensors"], payload)

        payload = json.loads(text_of(await h.call("comfy_list_models", query="没有这个模型")))
        check("查不到给建议而不是空回", "建议" in payload, payload)

        schema = json.loads(
            text_of(await h.call("comfy_node_schema", **{"class": "CheckpointLoaderSimple"}))
        )
        ckpt = [item for item in schema["inputs"] if item["name"] == "ckpt_name"][0]
        check("节点详情标出模型目录", ckpt.get("model_kind") == "checkpoints", ckpt)
        check("节点详情标出可选总数", ckpt.get("model_files_total") == 2, ckpt)


async def test_models_without_endpoint():
    print("\n[10] 老版本 ComfyUI（没有 /models）")
    reset_caches()
    config = make_config()
    comfy = FakeGraphComfy(config)
    comfy.no_models_endpoint = True
    async with Harness(comfy, config) as h:
        payload = json.loads(text_of(await h.call("comfy_list_models")))
        check("退化成只看节点定义", "只读到节点定义" in payload["来源"], payload.get("来源"))
        check(
            "照样列得出文件",
            payload["模型"]["checkpoints"]["files"] == ["a.safetensors", "b.safetensors"],
            payload["模型"],
        )


async def test_params_echo():
    print("\n[11] 一次生成用了什么参数")
    reset_caches()
    config = make_config()
    comfy = FakeGraphComfy(config)
    async with Harness(comfy, config) as h:
        result = await h.call("comfy_validate_graph", graph=good_graph())
        text = text_of(result)
        check("校验通过时预告要加载的模型", "会加载的模型" in text, text)
        check("点名具体模型文件", "checkpoints=a.safetensors" in text, text)

        result = await h.call("comfy_run_graph", graph=probed_graph())
        text = text_of(result)
        check("跑完回显模型", "模型：" in text and "a.safetensors" in text, text)
        check("跑完回显提示词", "a cat" in text, text)
        check("跑完回显 seed 和步数", "5.seed=7" in text and "5.steps=20" in text, text)
        check("跑完回显尺寸", "4.width=512" in text, text)


async def test_model_file_typo():
    print("\n[12] 模型文件名写错时怎么提示")
    reset_caches()
    async with Harness() as h:
        broken = good_graph()
        broken["1"]["inputs"]["ckpt_name"] = "a-safe tensors.safetensors"
        result = await h.call("comfy_validate_graph", graph=broken)
        text = text_of(result)
        check("写错模型名是错误响应", is_error(result), text[:200])
        check("说清是模型文件不存在", "没有 " in text and "这个模型文件" in text, text[:400])
        check("告诉一共几个可选", "共 2 个可选" in text, text[:400])
        check("给出最接近的名字", "最接近" in text, text[:500])
        check("提示去查模型清单", "comfy_list_models" in text, text[-300:])


async def amain():
    await test_catalog()
    await test_schema()
    await test_validate()
    await test_run_with_probe()
    await test_run_failure_diagnosis()
    await test_timeout_then_resume()
    await test_save_as_tool()
    await test_progress_line()
    await test_models()
    await test_models_without_endpoint()
    await test_params_echo()
    await test_model_file_typo()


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
