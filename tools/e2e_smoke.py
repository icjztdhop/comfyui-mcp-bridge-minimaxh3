#!/usr/bin/env python3
"""真实 stdio MCP 端到端冒烟：不起假 ComfyUI，直接跑真进程 + 真服务器。

单元测试用内存流假造 ComfyUI，覆盖的是逻辑；这个脚本覆盖的是"接上真东西
到底行不行"——它一上来就是 `python mcp_server.py` 子进程 + 真 MCP 握手，
任何环境问题（代理劫持、SDK 版本、图片上传、权重缺失、显存不足）都会在这里
现形。仓库里那几个"单测全绿但用不了"的 bug 就是这么抓出来的。

用法::

    export COMFY_URL=http://127.0.0.1:8188
    python tools/e2e_smoke.py list          # 列工具 + 打印目标工具的端口表
    python tools/e2e_smoke.py run           # 真跑一次生成（默认 8 张图、5 秒）
    python tools/e2e_smoke.py run --via escape \
        --override "119.vae_name=minimax_h3_video_vae_int8_convrot.safetensors"

    # 想跑别的工具/别的图
    python tools/e2e_smoke.py run --tool my_tool --images 2 --duration 3

环境变量:
    COMFY_URL            必填，ComfyUI 地址
    E2E_IMAGES           参考图目录，默认 ./test_images（存 ref_image_0.png ...）
    COMFY_MCP_OUTPUT_DIR 产物落盘目录，默认 ./outputs
"""
import argparse
import asyncio
import base64
import json
import os
import sys
import time

from mcp import ClientSession, StdioServerParameters

BUILTIN = {
    "comfy_list_workflows", "comfy_describe_workflow", "comfy_register_workflow",
    "comfy_delete_workflow", "comfy_upload_image", "comfy_list_input_images",
    "comfy_run_workflow", "comfy_result", "comfy_wait", "comfy_queue_status",
    "comfy_interrupt", "comfy_refresh_tools", "comfy_connection_problem",
}
from mcp.client.stdio import stdio_client

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(HERE)  # tools/ 的上一层就是仓库根（= ComfyUI 节点包）
COMFY_URL = (os.environ.get("COMFY_URL") or "http://127.0.0.1:8188").rstrip("/")
IMG_DIR = os.environ.get("E2E_IMAGES", os.path.join(os.path.dirname(HERE), "test_images"))
OUT_DIR = os.environ.get("COMFY_MCP_OUTPUT_DIR", os.path.join(HERE, "outputs"))


def g(obj, *names, default=None):
    """跨 SDK 版本取字段：1.x camelCase / 2.x snake_case。"""
    for n in names:
        if isinstance(obj, dict) and n in obj:
            return obj[n]
        if hasattr(obj, n):
            return getattr(obj, n)
    return default


def server_params() -> StdioServerParameters:
    env = dict(os.environ)
    env.update(
        {
            "COMFY_URL": COMFY_URL,
            "COMFY_MCP_TIMEOUT": "240",  # 冒烟阶段先给 4 分钟，超时验证 comfy_wait
            "COMFY_MCP_OUTPUT_DIR": OUT_DIR,
            "COMFY_MCP_LOG": "INFO",
            "PYTHONUNBUFFERED": "1",
            "PYTHONIOENCODING": "utf-8",
        }
    )
    # 别让全局代理污染子进程
    for k in ("http_proxy", "https_proxy", "HTTP_PROXY", "HTTPS_PROXY", "all_proxy", "ALL_PROXY"):
        env.pop(k, None)
    return StdioServerParameters(
        command=sys.executable,
        args=[os.path.join(REPO, "mcp_server.py")],
        env=env,
        cwd=REPO,
    )


def images(n: int) -> list[str]:
    out = []
    for i in range(n):
        p = os.path.join(IMG_DIR, f"ref_image_{i}.png")
        if os.path.exists(p):
            out.append(p)
    return out


async def open_session():
    params = server_params()
    os.makedirs(OUT_DIR, exist_ok=True)
    errlog = open(os.path.join(OUT_DIR, "e2e_stderr.log"), "w", encoding="utf-8")
    cm = stdio_client(params, errlog=errlog)
    read, write = await cm.__aenter__()
    session = await asyncio.wait_for(ClientSession(read, write).__aenter__(), 60)
    init = await asyncio.wait_for(session.initialize(), 60)
    return cm, session, init, errlog


async def cmd_list():
    cm, session, init, errlog = await open_session()
    try:
        print("server:", g(init, "server_info", "serverInfo").name)
        print("protocol:", g(init, "protocol_version", "protocolVersion"))
        tools = (await session.list_tools()).tools
        print(f"\ntools ({len(tools)}):")
        for t in tools:
            first = (t.description or "").strip().splitlines()[0] if t.description else ""
            print(f"  - {t.name}: {first[:100]}")
        target = next((t for t in tools if "minimax" in t.name.lower()), None)
        if target:
            print(f"\n=== schema: {target.name} ===")
            print(json.dumps(g(target, "input_schema", "inputSchema"), ensure_ascii=False, indent=2)[:6000])
    finally:
        await session.__aexit__(None, None, None)
        await cm.__aexit__(None, None, None)
        errlog.close()


async def cmd_run(args):
    imgs = images(args.images)
    print(f"参考图 {len(imgs)} 张: {[os.path.basename(p) for p in imgs]}")
    cm, session, init, errlog = await open_session()
    t0 = time.time()
    ticks = [0]

    async def on_progress(progress, total, message):
        # mcp 2.x 会 await 回调；返回 None 的同步函数在那边会报 TypeError
        ticks[0] += 1
        el = time.time() - t0
        limit = f"{total:.0f}s" if isinstance(total, (int, float)) else "-"
        print(f"  [progress {el:6.1f}s] 服务器进度 {progress:.0f}/{limit} {message or ''}")

    try:
        tools = (await session.list_tools()).tools
        name = args.tool
        if name is None:
            name = next((t.name for t in tools if t.name not in BUILTIN), None)
        if not name:
            print("!! 没有可跑的工作流工具，现有:", [t.name for t in tools])
            return 1
        schema = g(next(t for t in tools if t.name == name), "input_schema", "inputSchema")
        props = (schema or {}).get("properties") or {}
        required = (schema or {}).get("required") or []

        argv = {}
        # 参考图端口
        ref_keys = sorted([k for k in props if k.startswith("ref_image")])
        for k, p in zip(ref_keys, imgs):
            argv[k] = p
        # 提示词
        for k in ("prompt", "positive_prompt", "text"):
            if k in props:
                argv[k] = (
                    "参考图定义：\n"
                    "<ref_image_0> 到 <ref_image_7> 都是测试用参考图，只用于验证画质与连续性。\n\n"
                    "镜头：固定机位缓慢推近，画面从左向右平移，光线逐渐变亮。\n"
                    "动作时间轴：0-2 秒静止；2-5 秒画面中的元素轻微呼吸式浮动。\n"
                    "风格：干净清晰，颜色饱和，无文字无水印。"
                )
                break
        if "fast_mode" in props:
            argv["fast_mode"] = True
        if "duration" in props:
            argv["duration"] = float(args.duration)
        if "seed" in props:
            argv["seed"] = 12345
        if "width" in props:
            argv["width"] = args.width
        if "height" in props:
            argv["height"] = args.height

        print("\n调用参数:", json.dumps({k: (v if not isinstance(v, str) or os.path.exists(v) else v) for k, v in argv.items()}, ensure_ascii=False, indent=2))
        print(f"required={required}  未提供={[r for r in required if r not in argv]}")
        print()

        if args.via == "escape":
            payload = {"workflow": name, "inputs": argv, "wait": True, "timeout": 240}
            if args.override:
                ov = {}
                for item in args.override:
                    k, _, v = item.partition("=")
                    ov[k.strip()] = v.strip()
                payload["overrides"] = ov
                print("overrides:", payload["overrides"])
            res = await session.call_tool("comfy_run_workflow", payload, progress_callback=on_progress)
        else:
            res = await session.call_tool(name, argv, progress_callback=on_progress)
        el = time.time() - t0
        print(f"\n=== 用时 {el:.1f}s  isError={g(res, 'is_error', 'isError')} ===")
        for i, c in enumerate(res.content):
            if c.type == "text":
                print(f"[text {i}]\n{c.text}")
            elif c.type == "image":
                raw = base64.b64decode(c.data)
                out = os.path.join(OUT_DIR, f"inline_{i}.png")
                os.makedirs(OUT_DIR, exist_ok=True)
                with open(out, "wb") as f:
                    f.write(raw)
                print(f"[image {i}] {g(c, 'mime_type', 'mimeType')} {len(raw)}B -> {out}")
            else:
                print(f"[{c.type} {i}] {str(c)[:200]}")
        struct = g(res, "structured_content", "structuredContent")
        if struct:
            print("[structured]", json.dumps(struct, ensure_ascii=False)[:2000])
        return 0 if not g(res, "is_error", "isError") else 1
    finally:
        await session.__aexit__(None, None, None)
        await cm.__aexit__(None, None, None)
        errlog.close()


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("cmd", choices=["list", "run"], nargs="?", default="list")
    ap.add_argument("--duration", default=5)
    ap.add_argument("--width", default=768)
    ap.add_argument("--height", default=432)
    ap.add_argument("--images", type=int, default=8)
    ap.add_argument("--tool", default=None, help="要跑的工作流工具名，默认第一个非内置工具")
    ap.add_argument("--override", action="append", default=[], metavar="NODE.field=value")
    ap.add_argument("--via", choices=["tool", "escape"], default="tool",
                    help="tool=专属工具；escape=comfy_run_workflow+overrides")
    a = ap.parse_args()
    rc = asyncio.run(cmd_list() if a.cmd == "list" else cmd_run(a))
    sys.exit(rc or 0)


if __name__ == "__main__":
    main()
