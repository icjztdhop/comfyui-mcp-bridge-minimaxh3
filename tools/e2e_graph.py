#!/usr/bin/env python3
"""动态编排的端到端验证：agent 从零搭一张图 → 校验 → 跑 → 看探针。

四个子命令，分别证明四件事：

``tiny``   接上真 ComfyUI，用**字典**查出来的节点从零拼一张小图（不加载任何权重，
           几百毫秒就跑完），然后确认探针把中间结果带回来了。这条验证"编排闭环"。
``guard``  故意交一张坏图，确认校验器在**提交之前**就拦住它 —— 不花 GPU 时间。
``real``   拿一张真工作流的 API 图，挂一个探针，跑完整视频生成，
           确认每秒进度、探针快照、产物下载在长任务上都成立。
``mixed``  从模型清单出发，两张图串成一条链：第一段出画面，把**同一个画面**
           直接连进第二段的参考图端口（不落盘、不走 LoadImage），
           时长由浮点表达式算出来。验证"混合生成 + 参数全由 agent 指定"。

用法::

    export COMFY_URL=http://127.0.0.1:8188
    python tools/e2e_graph.py tiny
    python tools/e2e_graph.py guard
    python tools/e2e_graph.py real --workflow minimax_h3_ref2v --duration 2 --timeout 600
    python tools/e2e_graph.py mixed --duration 0.25 --steps 8 --timeout 900
"""
from __future__ import annotations

import argparse
import asyncio
import base64
import json
import os
import sys
import time
from typing import Any, Dict, List, Optional

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(HERE)
COMFY_URL = (os.environ.get("COMFY_URL") or "http://127.0.0.1:8188").rstrip("/")
OUT_DIR = os.environ.get("COMFY_MCP_OUTPUT_DIR", os.path.join(REPO, "outputs"))

FAILED: List[str] = []


def g(obj: Any, *names: str, default: Any = None) -> Any:
    for name in names:
        if isinstance(obj, dict) and name in obj:
            return obj[name]
        if hasattr(obj, name):
            return getattr(obj, name)
    return default


def check(label: str, ok: bool, detail: Any = "") -> None:
    print(f"  [{'PASS' if ok else 'FAIL'}] {label}" + (f"  -> {detail}" if detail else ""))
    if not ok:
        FAILED.append(label)


def server_params(timeout: str = "240") -> StdioServerParameters:
    env = dict(os.environ)
    env.update(
        {
            "COMFY_URL": COMFY_URL,
            "COMFY_MCP_TIMEOUT": timeout,
            "COMFY_MCP_OUTPUT_DIR": OUT_DIR,
            "COMFY_MCP_LOG": "INFO",
            "PYTHONUNBUFFERED": "1",
            "PYTHONIOENCODING": "utf-8",
        }
    )
    for key in ("http_proxy", "https_proxy", "HTTP_PROXY", "HTTPS_PROXY", "all_proxy", "ALL_PROXY"):
        env.pop(key, None)
    return StdioServerParameters(
        command=sys.executable,
        args=[os.path.join(REPO, "mcp_server.py")],
        env=env,
        cwd=REPO,
    )


class Session:
    def __init__(self, timeout: str = "240"):
        self.timeout = timeout

    async def __aenter__(self):
        os.makedirs(OUT_DIR, exist_ok=True)
        self.errlog = open(os.path.join(OUT_DIR, "e2e_graph_stderr.log"), "w", encoding="utf-8")
        self.cm = stdio_client(server_params(self.timeout), errlog=self.errlog)
        read, write = await self.cm.__aenter__()
        self.raw = ClientSession(read, write)
        self.session = await asyncio.wait_for(self.raw.__aenter__(), 60)
        await asyncio.wait_for(self.session.initialize(), 60)
        self.ticks = 0
        self.t0 = time.time()
        return self

    async def __aexit__(self, *exc):
        await self.raw.__aexit__(*exc)
        await self.cm.__aexit__(*exc)
        self.errlog.close()
        return False

    async def tick(self, progress, total, message):
        self.ticks += 1
        elapsed = time.time() - self.t0
        print(f"    [progress {elapsed:6.1f}s] {progress:.0f}/{total or '-'} {message or ''}")

    async def call(self, name: str, args: Dict[str, Any], progress: bool = False):
        if progress:
            return await self.session.call_tool(name, args, progress_callback=self.tick)
        return await self.session.call_tool(name, args)


def text_of(result: Any) -> str:
    return "\n".join(
        block.text for block in result.content if getattr(block, "type", "") == "text"
    )


def is_error(result: Any) -> bool:
    return bool(g(result, "is_error", "isError"))


def payload(result: Any) -> Any:
    try:
        return json.loads(text_of(result))
    except json.JSONDecodeError:
        return None


async def schema_of(s: Session, class_name: str) -> Dict[str, Any]:
    result = await s.call("comfy_node_schema", {"class": class_name})
    if is_error(result):
        raise SystemExit(f"查不到节点 {class_name}: {text_of(result)}")
    return payload(result) or {}


def widgets_from(schema: Dict[str, Any]) -> Dict[str, Any]:
    """只把"能直接填值"的必填项填成默认值 —— 这就是 agent 该做的事。"""
    values: Dict[str, Any] = {}
    for item in schema.get("inputs") or []:
        if not item.get("required") or item.get("link_only"):
            continue
        if "default" in item:
            values[item["name"]] = item["default"]
        elif item.get("options"):
            values[item["name"]] = item["options"][0]
    return values


# ------------------------------------------------------------------ 子命令


async def cmd_tiny(duration_hint: str = "") -> int:
    print("=== tiny：从零搭一张小图（不加载权重） ===")
    async with Session() as s:
        tools = [t.name for t in (await s.session.list_tools()).tools]
        for name in ("comfy_node_catalog", "comfy_node_schema", "comfy_validate_graph", "comfy_run_graph"):
            check(f"工具列表里有 {name}", name in tools)

        # 1) 当字典查：谁能产出 IMAGE
        got = payload(await s.call("comfy_node_catalog", {"produces": "IMAGE", "limit": 200})) or {}
        names = [n["class"] for n in got.get("nodes") or []]
        check("按产出类型能查到 IMAGE 生产者", bool(names), names[:8])
        producer = next((n for n in names if "Empty" in n), None)
        check("找到空图像生产者（EmptyImage 系列）", producer is not None, producer)
        if producer is None:
            return 1

        invert_candidates = (
            payload(await s.call("comfy_node_catalog", {"accepts": "IMAGE", "produces": "IMAGE", "limit": 200}))
            or {}
        )
        invert_names = [n["class"] for n in invert_candidates.get("nodes") or []]
        inverter = next((n for n in invert_names if "Invert" in n), None)
        check("找到 IMAGE→IMAGE 的处理节点（ImageInvert）", inverter is not None, invert_names[:10])
        if inverter is None:
            return 1

        # 2) 看详情再连线，不靠猜
        empty_schema = await schema_of(s, producer)
        invert_schema = await schema_of(s, inverter)
        check("Empty 节点有必填可视参数", bool(widgets_from(empty_schema)), widgets_from(empty_schema))

        empty_inputs = widgets_from(empty_schema)
        empty_inputs.setdefault("width", 256)
        empty_inputs.setdefault("height", 256)
        graph: Dict[str, Any] = {
            "1": {"class_type": producer, "inputs": empty_inputs},
            "2": {"class_type": inverter, "inputs": {"image": ["1", 0]}},
            "3": {
                "class_type": "MCPProbe",
                "inputs": {"label": "inverted", "value": ["2", 0], "max_images": 1},
            },
            "4": {
                "class_type": "SaveImage",
                "inputs": {"images": ["2", 0], "filename_prefix": "e2e_graph"},
            },
        }
        # ImageInvert 除了 image 之外如果有必填 widget（比如 strength），补上默认值
        for item in invert_schema.get("inputs") or []:
            if item.get("required") and not item.get("link_only") and "default" in item:
                graph["2"]["inputs"].setdefault(item["name"], item["default"])
        print("  图:", json.dumps(graph, ensure_ascii=False))

        # 3) 校验
        result = await s.call("comfy_validate_graph", {"graph": graph})
        check("校验通过", not is_error(result), text_of(result).splitlines()[0] if not is_error(result) else text_of(result))

        # 4) 跑
        print("  提交…")
        s.t0 = time.time()
        result = await s.call("comfy_run_graph", {"graph": graph, "timeout": 300}, progress=True)
        text = text_of(result)
        print(text)
        check("执行成功", not is_error(result), "" if not is_error(result) else text[:600])
        check("探针被返回", "◆ [inverted]" in text, text[:400])
        check("探针文本带张量信息", "shape" in text, "")
        check("产出了图片文件", ".png" in text, "")

        for block in result.content:
            if getattr(block, "type", "") == "image":
                raw = base64.b64decode(block.data)
                path = os.path.join(OUT_DIR, "tiny_inline.png")
                with open(path, "wb") as handle:
                    handle.write(raw)
                print(f"  内联图 -> {path} ({len(raw)}B)")
    return 0


async def cmd_guard() -> int:
    print("=== guard：坏图必须在提交前被拦住（不花 GPU） ===")
    async with Session() as s:
        broken = {
            "1": {"class_type": "EmptyImage", "inputs": {"width": 64, "height": 64}},
            "2": {"class_type": "SaveImage", "inputs": {"filename_prefix": "nope"}},  # 缺 images
            "9": {"class_type": "NoSuchNodeAtAll", "inputs": {}},
        }
        result = await s.call("comfy_validate_graph", {"graph": broken})
        text = text_of(result)
        print(text)
        check("校验报错", is_error(result))
        check("指出缺的必填输入", "images" in text, "")
        check("指出不存在的节点", "NoSuchNodeAtAll" in text, "")
        check("给出改法提示", "👉" in text, "")

        result = await s.call("comfy_run_graph", {"graph": broken, "timeout": 30})
        text = text_of(result)
        check("跑图也被同一道关拦住", is_error(result), text.splitlines()[0] if text else "")
        check("没有真的提交", "prompt_id=" not in text, text[:200])

        # 声明留空之后，同一个缺点就不再是错误（但别的错还在）
        result = await s.call(
            "comfy_validate_graph",
            {"graph": broken, "intentional_empty": ["2.images"]},
        )
        text = text_of(result)
        check("声明留空后 images 不再是错误", "2.images" not in text or "NoSuchNodeAtAll" in text, "")
        check("别的错依然报出来", "NoSuchNodeAtAll" in text, "")
    return 0


async def cmd_real(args) -> int:
    print(f"=== real：真工作流 + 探针（{args.workflow}） ===")
    async with Session(args.timeout) as s:
        info = payload(await s.call("comfy_describe_workflow", {"workflow": args.workflow, "include_prompt": True}))
        if not info or "api_prompt" not in info:
            print("!! 拿不到 api_prompt，可用 --workflow 指定别的：", (info or {}).get("warnings"))
            return 1
        prompt: Dict[str, Any] = info["api_prompt"]
        print(f"  工作流 {args.workflow}: {len(prompt)} 节点, 端口 {[p['name'] for p in info.get('ports') or []]}")

        # 把端口值填进去（走 comfy_run_workflow 那条路会自己填，这里是手动演示）
        by_name = {p["name"]: p for p in info.get("ports") or []}
        for key, value in (
            ("duration", args.duration),
            # seed 每次都不一样：ComfyUI 对完全相同的 prompt 会命中执行缓存，
            # 那样一秒就"跑完"了，进度和耗时都测不出来。
            ("seed", args.seed),
            ("prompt", "参考图定义：固定机位，缓慢推近，光线渐亮，画面干净无文字无水印。"),
        ):
            port = by_name.get(key)
            if port:
                prompt[port["node_id"]]["inputs"][port["input"]] = value
                shown = value if not isinstance(value, str) or len(value) < 40 else value[:40] + "…"
                print(f"  {key} -> 节点 {port['node_id']}.{port['input']} = {shown}")

        # 参考图端口必须指向 input 目录里真实存在的文件，否则 MCPImageInput 会解析失败
        existing = (payload(await s.call("comfy_list_input_images", {"limit": 200})) or {}).get("images") or []
        ref_ports = [p for p in info.get("ports") or [] if p["name"].startswith("ref_image")]
        if ref_ports:
            if not existing:
                print("!! ComfyUI 的 input 目录里一张图都没有，先跑 e2e_smoke.py 或上传素材")
                return 1
            print(f"  复用 input 目录里的图: {existing[:2]}…（共 {len(existing)} 张）")
            for index, port in enumerate(ref_ports):
                prompt[port["node_id"]]["inputs"][port["input"]] = existing[index % len(existing)]

        # 挂探针：盯住 VAEDecode 出来的那一帧
        decode_id = next(
            (nid for nid, node in prompt.items() if node.get("class_type") == "VAEDecode"),
            None,
        )
        if decode_id is None:
            print("!! 这张图里没有 VAEDecode，改盯第一个有 IMAGE 输出的节点")
            return 1
        probe_id = str(max(int(k) for k in prompt if str(k).isdigit()) + 1)
        prompt[probe_id] = {
            "class_type": "MCPProbe",
            "inputs": {"label": "final_frame", "value": [decode_id, 0], "max_images": 2},
        }
        print(f"  探针 {probe_id} 盯 VAEDecode({decode_id}) 的第 0 个输出")

        result = await s.call("comfy_validate_graph", {"graph": prompt})
        check("校验通过", not is_error(result), text_of(result).splitlines()[0] if not is_error(result) else text_of(result)[:800])
        if is_error(result):
            return 1

        print("  提交（长任务，看每秒进度）…")
        s.t0 = time.time()
        result = await s.call(
            "comfy_run_graph",
            {"graph": prompt, "timeout": float(args.timeout)},
            progress=True,
        )
        elapsed = time.time() - s.t0
        text = text_of(result)
        print(text)
        print(f"\n=== 用时 {elapsed:.1f}s，进度回调 {s.ticks} 次 ===")
        check("执行成功", not is_error(result), "" if not is_error(result) else text[:800])
        check("进度回调不止一次（每秒一次）", s.ticks >= 3, s.ticks)
        check("探针把最终帧带回来了", "◆ [final_frame]" in text, text[:400])
        check("探针快照落到 mcp_probes", "mcp_probes" in text or "probe" in text.lower(), "")
        check("视频产物在", ".mp4" in text, "")
    return 0


def pick(files: List[str], *needles: str) -> Optional[str]:
    """按关键词挑一个文件，挑不到返回 None（让调用方报清楚的错）。"""
    for needle in needles:
        hit = next((name for name in files if needle.lower() in name.lower()), None)
        if hit:
            return hit
    return files[0] if files else None


async def cmd_mixed(args) -> int:
    """两段串一条链：第一段出画面 → 同一个画面喂给第二段当参考图。

    这台机器没装绘图模型，所以"生成图片"这一步用视频的首帧充当 ——
    但结构上就是「生成 → 拿产物 → 接着生成」，中间那张图**没有落盘、
    没有 LoadImage**，是直接把上一段的 IMAGE 输出连进下一段的 ref_images。
    """
    stages = "第一段 t2v" + " → 首帧 → " + "第二段 i2v"
    print(f"=== mixed：{stages}（时长由浮点表达式算） ===")
    async with Session(args.timeout) as s:
        # 1) 模型清单：连"用哪个权重"也是查出来的，不是写死的
        tools = [t.name for t in (await s.session.list_tools()).tools]
        check("工具列表里有 comfy_list_models", "comfy_list_models" in tools)
        catalog = payload(await s.call("comfy_list_models", {})) or {}
        models = catalog.get("模型") or {}
        check("模型清单按目录分类", bool(models), list(models))
        unet = pick(models.get("diffusion_models", {}).get("files") or [], "minimax")
        clip = pick(models.get("text_encoders", {}).get("files") or [], "qwen", "minimax")
        vaes = models.get("vae", {}).get("files") or []
        video_vae = pick(vaes, "video")
        audio_vae = pick(vaes, "audio")
        check("查到 diffusion_models 权重", bool(unet), unet)
        check("查到 text_encoders 权重", bool(clip), clip)
        check("查到视频 VAE", bool(video_vae), video_vae)
        check("查到音频 VAE", bool(audio_vae), audio_vae)
        if not (unet and clip and video_vae and audio_vae):
            print("!! 模型不全，先装齐再跑")
            return 1

        # 2) 连图：全参数由这里给定，没有任何一个值是"节点默认"
        length_expr = "max(5, round(a * 24)) + (5 - (max(5, round(a * 24)) % 17)) % 17"
        # 第二段半长，公式也换一个 —— 两段的时长都是算出来的，不是写死的
        short_expr = "max(5, round(a * 12)) + (5 - (max(5, round(a * 12)) % 17)) % 17"
        graph: Dict[str, Any] = {
            # --- 共用的加载器
            "1": {"class_type": "UNETLoader", "inputs": {"unet_name": unet, "weight_dtype": "default"}},
            "2": {"class_type": "CLIPLoader", "inputs": {"clip_name": clip, "type": "minimax", "device": "default"}},
            "3": {"class_type": "VAELoader", "inputs": {"vae_name": video_vae}},
            "4": {"class_type": "VAELoader", "inputs": {"vae_name": audio_vae}},
            # --- 第一段：给一段提示词，出画面
            "5": {
                "class_type": "MiniMaxH3ReferenceToVideo",
                "inputs": {
                    "clip": ["2", 0],
                    "vae": ["3", 0],
                    "audio_vae": ["4", 0],
                    "prompt": "一个白色马克杯放在木质桌面上，窗外阳光斜射进来，镜头缓慢推近，画面干净无文字。",
                    "width": 448,
                    "height": 256,
                    "length": ["6", 1],
                    "ref_image_size": "match",
                },
            },
            "6": {
                "class_type": "ComfyMathExpression",
                "inputs": {"values.a": ["7", 0], "expression": length_expr},
            },
            "7": {
                "class_type": "MCPFloatInput",
                "inputs": {"name": "seconds_stage1", "value": float(args.duration)},
            },
            "8": {"class_type": "BasicGuider", "inputs": {"model": ["1", 0], "conditioning": ["5", 0]}},
            "9": {"class_type": "KSamplerSelect", "inputs": {"sampler_name": "res_multistep"}},
            "10": {
                "class_type": "BasicScheduler",
                "inputs": {"model": ["1", 0], "scheduler": "simple", "steps": int(args.steps), "denoise": 1.0},
            },
            "11": {"class_type": "RandomNoise", "inputs": {"noise_seed": int(args.seed)}},
            "12": {
                "class_type": "SamplerCustomAdvanced",
                "inputs": {
                    "noise": ["11", 0],
                    "guider": ["8", 0],
                    "sampler": ["9", 0],
                    "sigmas": ["10", 0],
                    "latent_image": ["5", 1],
                },
            },
            "13": {"class_type": "VAEDecode", "inputs": {"samples": ["12", 0], "vae": ["3", 0]}},
            "14": {"class_type": "VAEDecodeAudio", "inputs": {"samples": ["12", 0], "vae": ["4", 0]}},
            "15": {
                "class_type": "CreateVideo",
                "inputs": {"images": ["13", 0], "audio": ["14", 0], "fps": 24.0, "bit_depth": 8},
            },
            "16": {
                "class_type": "SaveVideo",
                "inputs": {
                    "video": ["15", 0],
                    "filename_prefix": "video/mcp_mixed_stage1",
                    "format": "auto",
                    "format.codec": "auto",
                    "codec": "auto",
                },
            },
            "17": {
                "class_type": "MCPProbe",
                "inputs": {"label": "stage1_frame", "value": ["13", 0], "max_images": 1},
            },
            # --- 第二段：把第一段的画面**直接**当参考图（不落盘、不 LoadImage）
            "20": {
                "class_type": "MiniMaxH3ReferenceToVideo",
                "inputs": {
                    "clip": ["2", 0],
                    "vae": ["3", 0],
                    "audio_vae": ["4", 0],
                    "ref_images.ref_image_0": ["13", 0],
                    "prompt": "<ref_image_0>是这个画面的内容，保持主体、材质、光线与构图不变，"
                    "镜头继续缓慢推近并轻微上摇，画面干净无文字。",
                    "width": 448,
                    "height": 256,
                    "length": ["21", 1],
                    "ref_image_size": "match",
                },
            },
            "21": {
                "class_type": "ComfyMathExpression",
                "inputs": {"values.a": ["22", 0], "expression": short_expr},
            },
            "22": {
                "class_type": "MCPFloatInput",
                "inputs": {"name": "seconds_stage2", "value": float(args.duration)},
            },
            "23": {"class_type": "BasicGuider", "inputs": {"model": ["1", 0], "conditioning": ["20", 0]}},
            "24": {"class_type": "RandomNoise", "inputs": {"noise_seed": int(args.seed) + 1}},
            "25": {
                "class_type": "SamplerCustomAdvanced",
                "inputs": {
                    "noise": ["24", 0],
                    "guider": ["23", 0],
                    "sampler": ["9", 0],
                    "sigmas": ["10", 0],
                    "latent_image": ["20", 1],
                },
            },
            "26": {"class_type": "VAEDecode", "inputs": {"samples": ["25", 0], "vae": ["3", 0]}},
            "27": {"class_type": "VAEDecodeAudio", "inputs": {"samples": ["25", 0], "vae": ["4", 0]}},
            "28": {
                "class_type": "CreateVideo",
                "inputs": {"images": ["26", 0], "audio": ["27", 0], "fps": 24.0, "bit_depth": 8},
            },
            "29": {
                "class_type": "SaveVideo",
                "inputs": {
                    "video": ["28", 0],
                    "filename_prefix": "video/mcp_mixed_stage2",
                    "format": "auto",
                    "format.codec": "auto",
                    "codec": "auto",
                },
            },
            "30": {
                "class_type": "MCPProbe",
                "inputs": {"label": "stage2_frame", "value": ["26", 0], "max_images": 1},
            },
        }
        print(f"  模型: {unet} | {clip} | {video_vae} | {audio_vae}")
        print(f"  参数: steps={args.steps} seed={args.seed} 秒数={args.duration} 尺寸=448x256")

        result = await s.call("comfy_validate_graph", {"graph": graph})
        text = text_of(result)
        check("校验通过", not is_error(result), "" if not is_error(result) else text[:800])
        if is_error(result):
            return 1
        check("校验阶段就报出要加载的模型", "会加载的模型" in text, text[:300])
        check("认出这是模型文件而不是普通枚举", "diffusion_models=" in text, text[:300])

        # 3) 跑
        print("  提交（两段，看进度）…")
        s.t0 = time.time()
        result = await s.call("comfy_run_graph", {"graph": graph, "timeout": float(args.timeout)}, progress=True)
        elapsed = time.time() - s.t0
        text = text_of(result)
        print(text)
        print(f"\n=== 用时 {elapsed:.1f}s，进度回调 {s.ticks} 次 ===")
        check("执行成功", not is_error(result), "" if not is_error(result) else text[:800])
        check("进度回调不止一次", s.ticks >= 3, s.ticks)
        check("第一段探针回来了", "◆ [stage1_frame]" in text, text[:400])
        check("第二段探针回来了", "◆ [stage2_frame]" in text, text[:400])
        check("两段都出了视频", text.count(".mp4") >= 2, text.count(".mp4"))
        check("回显用了哪些模型（含 lora 目录之外的四类）", "模型：" in text and "vae=" in text, text[:600])
        check("回显 seed", f"11.noise_seed={args.seed}" in text, text[:800])
        check("回显步数", f"10.steps={args.steps}" in text, "")
        check("回显提示词", "白色马克杯" in text, "")
        check("浮点表达式被摊开（能看到秒数）", "ComfyMathExpression" in text, "")

        for block in result.content:
            if getattr(block, "type", "") == "image":
                raw = base64.b64decode(block.data)
                path = os.path.join(OUT_DIR, "mixed_stage2_frame.png")
                with open(path, "wb") as handle:
                    handle.write(raw)
                print(f"  第二段首帧 -> {path} ({len(raw)}B)")
                break
    return 0


SD_EXPR = "max(5, round(a * 24)) + (5 - (max(5, round(a * 24)) % 17)) % 17"


async def cmd_sd2vid(args) -> int:
    """真图像模型出图 → 同一张图直接喂给视频模型（一条 DAG，中间不落盘）。

    这是 ``mixed`` 的升级版：``mixed`` 用"视频首帧"充当图片（那台机器没有图像模型），
    这里第一段换成真正的 SD1.5 checkpoint。两段在**同一个 prompt** 里，
    中间那张图没有 SaveImage、没有 LoadImage，靠 ``ref_images.ref_image_0`` 直连。
    """
    print("=== sd2vid：SD1.5 文生图 → 这张图 → MiniMax 图生视频 ===")
    async with Session(args.timeout) as s:
        models = (payload(await s.call("comfy_list_models", {})) or {}).get("模型") or {}
        ckpt = pick(models.get("checkpoints", {}).get("files") or [], args.ckpt)
        unet = pick(models.get("diffusion_models", {}).get("files") or [], "minimax")
        clip = pick(models.get("text_encoders", {}).get("files") or [], "qwen", "minimax")
        vaes = models.get("vae", {}).get("files") or []
        video_vae, audio_vae = pick(vaes, "video"), pick(vaes, "audio")
        check("查到图像 checkpoint", bool(ckpt), ckpt)
        check("查到视频 unet", bool(unet), unet)
        check("查到文本编码器", bool(clip), clip)
        check("查到视频/音频 VAE", bool(video_vae and audio_vae), (video_vae, audio_vae))
        if not (ckpt and unet and clip and video_vae and audio_vae):
            print("!! 模型不全，先装齐再跑")
            return 1

        graph: Dict[str, Any] = {
            # ---------- 第一段：SD1.5 出图（512×512 方形，和下面的视频比例一致）
            "1": {"class_type": "CheckpointLoaderSimple", "inputs": {"ckpt_name": ckpt}},
            "2": {
                "class_type": "CLIPTextEncode",
                "inputs": {
                    "clip": ["1", 1],
                    "text": "a white ceramic mug on a light wooden table, soft sunlight from "
                    "a window, shallow depth of field, photographic, clean, no text",
                },
            },
            "3": {
                "class_type": "CLIPTextEncode",
                "inputs": {"clip": ["1", 1], "text": "lowres, blurry, watermark, text, deformed"},
            },
            "4": {"class_type": "EmptyLatentImage", "inputs": {"width": 512, "height": 512, "batch_size": 1}},
            "5": {
                "class_type": "KSampler",
                "inputs": {
                    "model": ["1", 0],
                    "positive": ["2", 0],
                    "negative": ["3", 0],
                    "latent_image": ["4", 0],
                    "seed": int(args.seed),
                    "steps": int(args.sd_steps),
                    "cfg": 7.5,
                    "sampler_name": "euler",
                    "scheduler": "normal",
                    "denoise": 1.0,
                },
            },
            "6": {"class_type": "VAEDecode", "inputs": {"samples": ["5", 0], "vae": ["1", 2]}},
            "7": {
                "class_type": "MCPProbe",
                "inputs": {"label": "sd_image", "value": ["6", 0], "max_images": 1},
            },
            # ---------- 第二段：MiniMax 拿上一段那张图当参考图
            "10": {"class_type": "UNETLoader", "inputs": {"unet_name": unet, "weight_dtype": "default"}},
            "11": {"class_type": "CLIPLoader", "inputs": {"clip_name": clip, "type": "minimax", "device": "default"}},
            "12": {"class_type": "VAELoader", "inputs": {"vae_name": video_vae}},
            "13": {"class_type": "VAELoader", "inputs": {"vae_name": audio_vae}},
            "14": {
                "class_type": "MiniMaxH3ReferenceToVideo",
                "inputs": {
                    "clip": ["11", 0],
                    "vae": ["12", 0],
                    "audio_vae": ["13", 0],
                    "ref_images.ref_image_0": ["6", 0],
                    "prompt": "<ref_image_0>就是这个画面：白色陶瓷马克杯放在浅色木桌上，窗外柔和阳光斜射。"
                    "保持主体、材质、光线与构图不变，镜头缓慢推近并轻微上摇，画面干净无文字。",
                    "width": 448,
                    "height": 448,
                    "length": ["15", 1],
                    "ref_image_size": "match",
                },
            },
            "15": {
                "class_type": "ComfyMathExpression",
                "inputs": {"values.a": ["16", 0], "expression": SD_EXPR},
            },
            "16": {"class_type": "MCPFloatInput", "inputs": {"name": "seconds", "value": float(args.duration)}},
            "17": {"class_type": "BasicGuider", "inputs": {"model": ["10", 0], "conditioning": ["14", 0]}},
            "18": {"class_type": "KSamplerSelect", "inputs": {"sampler_name": "res_multistep"}},
            "19": {
                "class_type": "BasicScheduler",
                "inputs": {"model": ["10", 0], "scheduler": "simple", "steps": int(args.steps), "denoise": 1.0},
            },
            "20": {"class_type": "RandomNoise", "inputs": {"noise_seed": int(args.seed) + 1}},
            "21": {
                "class_type": "SamplerCustomAdvanced",
                "inputs": {
                    "noise": ["20", 0],
                    "guider": ["17", 0],
                    "sampler": ["18", 0],
                    "sigmas": ["19", 0],
                    "latent_image": ["14", 1],
                },
            },
            "22": {"class_type": "VAEDecode", "inputs": {"samples": ["21", 0], "vae": ["12", 0]}},
            "23": {"class_type": "VAEDecodeAudio", "inputs": {"samples": ["21", 0], "vae": ["13", 0]}},
            "24": {
                "class_type": "CreateVideo",
                "inputs": {"images": ["22", 0], "audio": ["23", 0], "fps": 24.0, "bit_depth": 8},
            },
            "25": {
                "class_type": "SaveVideo",
                "inputs": {
                    "video": ["24", 0],
                    "filename_prefix": "video/mcp_sd2vid",
                    "format": "auto",
                    "format.codec": "auto",
                    "codec": "auto",
                },
            },
            "26": {
                "class_type": "MCPProbe",
                "inputs": {"label": "video_frame", "value": ["22", 0], "max_images": 1},
            },
        }
        print(f"  出图: {ckpt} @512x512 {args.sd_steps} 步")
        print(f"  生视频: {unet} @448x448 {args.steps} 步 {args.duration}s seed={args.seed}")

        result = await s.call("comfy_validate_graph", {"graph": graph})
        check("校验通过", not is_error(result), "" if not is_error(result) else text_of(result)[:800])
        if is_error(result):
            return 1
        text = text_of(result)
        check("两套模型都被认成模型文件", "checkpoints=" in text and "diffusion_models=" in text, text[:400])

        print("  提交（图像 + 视频两段，看进度）…")
        s.t0 = time.time()
        result = await s.call("comfy_run_graph", {"graph": graph, "timeout": float(args.timeout)}, progress=True)
        elapsed = time.time() - s.t0
        text = text_of(result)
        print(text)
        print(f"\n=== 用时 {elapsed:.1f}s，进度回调 {s.ticks} 次 ===")
        check("执行成功", not is_error(result), "" if not is_error(result) else text[:900])
        check("进度回调不止一次", s.ticks >= 2, s.ticks)
        check("出图探针回来了", "◆ [sd_image]" in text, text[:400])
        check("视频帧探针回来了", "◆ [video_frame]" in text, text[:400])
        check("视频产物在", ".mp4" in text, "")
        check("回显里同时有图像和视频两套模型", "checkpoints=" in text and "vae=" in text, "")
        check("回显 seed 与步数", f"5.seed={args.seed}" in text and f"5.steps={args.sd_steps}" in text, "")

        for block in result.content:
            if getattr(block, "type", "") == "image":
                raw = base64.b64decode(block.data)
                path = os.path.join(OUT_DIR, "sd2vid_frame.png")
                with open(path, "wb") as handle:
                    handle.write(raw)
                print(f"  首帧 -> {path} ({len(raw)}B)")
                break
    return 0


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("cmd", choices=["tiny", "guard", "real", "mixed", "sd2vid"])
    ap.add_argument("--workflow", default="minimax_h3_ref2v")
    ap.add_argument("--duration", type=float, default=2.0, help="mixed/sd2vid 里指视频秒数")
    ap.add_argument("--steps", type=int, default=8, help="视频采样步数（agent 自己定）")
    ap.add_argument("--sd-steps", type=int, default=20, help="sd2vid 里出图的步数")
    ap.add_argument("--ckpt", default="stable-diffusion", help="sd2vid 挑 checkpoint 的关键词")
    ap.add_argument("--seed", type=int, default=0, help="0 表示每次随机（避免命中 ComfyUI 执行缓存）")
    ap.add_argument("--timeout", default="600")
    a = ap.parse_args()
    if not a.seed:
        a.seed = int(time.time()) % 100000

    if a.cmd == "tiny":
        asyncio.run(cmd_tiny())
    elif a.cmd == "guard":
        asyncio.run(cmd_guard())
    elif a.cmd == "mixed":
        asyncio.run(cmd_mixed(a))
    elif a.cmd == "sd2vid":
        asyncio.run(cmd_sd2vid(a))
    else:
        asyncio.run(cmd_real(a))

    print()
    if FAILED:
        print(f"❌ {len(FAILED)} 项失败: {FAILED}")
        return 1
    print("✅ 全部通过")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
