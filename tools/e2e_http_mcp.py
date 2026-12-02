#!/usr/bin/env python3
"""HTTP MCP 端点的端到端验收：只用一个 URL，不依赖 mcp SDK。

验的是「客户端只连一个端口」这条链在真机上通不通：

    initialize → notifications/initialized → tools/list → tools/call

默认会真跑一张 256x256 / 1 步的图（约 2 秒），顺便验证产物内联。

    python tools/e2e_http_mcp.py
    python tools/e2e_http_mcp.py --url http://1.2.3.4:8188
    python tools/e2e_http_mcp.py --no-run        # 只验协议和只读工具，不占 GPU
"""

from __future__ import annotations

import argparse
import base64
import json
import os
import sys
import urllib.request

OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))
BASE = ""
SESSION = {"id": None}
STATUS = {"ok": 0, "fail": 0}

# 给了 --save 就把内联回来的产物落盘，方便人眼核对"协议通了、图也是对的"。
SAVE_DIR = ""


def check(label: str, cond: bool, detail: object = "") -> None:
    if cond:
        STATUS["ok"] += 1
        print(f"  [OK] {label}")
    else:
        STATUS["fail"] += 1
        print(f"  [FAIL] {label}  {str(detail)[:300]}")


def rpc(method: str, params=None, msg_id: int = 1, notify: bool = False):
    body = {"jsonrpc": "2.0", "method": method}
    if not notify:
        body["id"] = msg_id
    if params is not None:
        body["params"] = params
    headers = {"Content-Type": "application/json", "Accept-Encoding": "identity"}
    if SESSION["id"]:
        headers["Mcp-Session-Id"] = SESSION["id"]
    req = urllib.request.Request(
        BASE, data=json.dumps(body).encode(), headers=headers, method="POST"
    )
    with OPENER.open(req, timeout=300) as resp:
        sid = resp.headers.get("Mcp-Session-Id")
        if sid:
            SESSION["id"] = sid
        raw = resp.read().decode("utf-8", "replace")
        return resp.status, (json.loads(raw) if raw else None)


SD_GRAPH = {
    "1": {"class_type": "CheckpointLoaderSimple",
          "inputs": {"ckpt_name": "v1-5-pruned-emaonly-fp16.safetensors"}},
    "2": {"class_type": "CLIPTextEncode",
          "inputs": {"clip": ["1", 1], "text": "a red apple on a white table"}},
    "3": {"class_type": "CLIPTextEncode",
          "inputs": {"clip": ["1", 1], "text": "blurry"}},
    "4": {"class_type": "EmptyLatentImage",
          "inputs": {"width": 256, "height": 256, "batch_size": 1}},
    "5": {"class_type": "KSampler",
          "inputs": {"model": ["1", 0], "positive": ["2", 0], "negative": ["3", 0],
                     "latent_image": ["4", 0], "seed": 7, "steps": 1, "cfg": 7.0,
                     "sampler_name": "euler", "scheduler": "normal", "denoise": 1.0}},
    "6": {"class_type": "VAEDecode", "inputs": {"samples": ["5", 0], "vae": ["1", 2]}},
    "7": {"class_type": "MCPProbe",
          "inputs": {"label": "out", "value": ["6", 0], "max_images": 1}},
    "8": {"class_type": "SaveImage",
          "inputs": {"images": ["6", 0], "filename_prefix": "http_mcp_probe"}},
}


def tiny_png(r: int, g: int, b: int, size: int = 64) -> bytes:
    """造一张纯色 PNG。纯标准库——验收脚本不该为了一张占位图去依赖 Pillow。"""
    import struct
    import zlib

    raw = b"".join(b"\x00" + bytes([r, g, b]) * size for _ in range(size))

    def chunk(tag: bytes, data: bytes) -> bytes:
        body = tag + data
        return (struct.pack(">I", len(data)) + body
                + struct.pack(">I", zlib.crc32(body) & 0xFFFFFFFF))

    ihdr = struct.pack(">IIBBBBB", size, size, 8, 2, 0, 0, 0)
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr)
            + chunk(b"IDAT", zlib.compress(raw)) + chunk(b"IEND", b""))


def call(name: str, args: dict, msg_id: int = 1, timeout: int = 300):
    _, body = rpc("tools/call", {"name": name, "arguments": args}, msg_id)
    return body["result"]


def main(run_graph: bool, workflow_to_run: str = "", duration: float = 1.0) -> None:
    print("=" * 64)
    print(f"目标 {BASE}")

    print("[1] initialize")
    status, body = rpc("initialize", {
        "protocolVersion": "2025-06-18",
        "capabilities": {},
        "clientInfo": {"name": "e2e", "version": "0"},
    })
    check(f"HTTP {status}", status == 200)
    result = body["result"]
    check("协议版本", result["protocolVersion"] == "2025-06-18", result.get("protocolVersion"))
    check("声明 tools", "tools" in result["capabilities"])
    check("拿到 session", bool(SESSION["id"]))
    check("有 instructions", bool(result.get("instructions")))

    print("[2] notifications/initialized")
    status, body = rpc("notifications/initialized", notify=True)
    check(f"202 且无 body（{status}）", status == 202 and body is None, body)

    print("[3] tools/list")
    status, body = rpc("tools/list", {}, 2)
    tools = body["result"]["tools"]
    names = [t["name"] for t in tools]
    builtin = [n for n in names if n.startswith("comfy_")]
    workflow = [n for n in names if not n.startswith("comfy_")]
    check("17 个内置工具", len(builtin) == 17, len(builtin))
    check("每个工具都有 description", all(t.get("description") for t in tools))
    check("每个工具都有 inputSchema",
          all(isinstance(t.get("inputSchema"), dict) for t in tools))
    print(f"       内置 {len(builtin)} + 工作流 {len(workflow)}：{', '.join(workflow) or '无'}")

    print("[4] tools/call 只读工具")
    status, body = rpc("tools/call", {"name": "comfy_queue_status", "arguments": {}}, 3)
    text = body["result"]["content"][0]["text"]
    check("队列状态能读", body["result"].get("isError") is not True, text[:160])
    print(f"       {text.splitlines()[0]}")

    status, body = rpc("tools/call", {
        "name": "comfy_list_models", "arguments": {"kind": "diffusion_models"}
    }, 4)
    text = body["result"]["content"][0]["text"]
    check("模型清单是 JSON", text.lstrip().startswith("{"), text[:120])

    status, body = rpc("tools/call", {
        "name": "comfy_node_catalog", "arguments": {"query": "KSampler", "limit": 3}
    }, 5)
    check("节点字典能查", "KSampler" in body["result"]["content"][0]["text"])

    print("[5] 坏图必须在提交前被拦住")
    status, body = rpc("tools/call", {
        "name": "comfy_validate_graph",
        "arguments": {"graph": {"1": {"class_type": "NoSuchNode", "inputs": {}}}},
    }, 6)
    result = body["result"]
    check("isError=true", result.get("isError") is True, result)
    bad = result["content"][0]["text"]
    check("点名不存在的节点", "NoSuchNode" in bad, bad[:200])

    print("[6] 协议错与工具错要分清")
    status, body = rpc("no/such/method", {}, 7)
    check("未知方法 -> JSON-RPC error", body.get("error", {}).get("code") == -32601, body)
    status, body = rpc("tools/call", {"name": "comfy_nope", "arguments": {}}, 8)
    check("未知工具 -> result.isError", body["result"].get("isError") is True, body)

    print("[7] 工作流工具")
    status, body = rpc("tools/call", {"name": "comfy_list_workflows", "arguments": {}}, 9)
    check("列出工作流", body["result"].get("isError") is not True)
    if workflow:
        status, body = rpc("tools/call", {
            "name": "comfy_describe_workflow", "arguments": {"workflow": workflow[0]}
        }, 10)
        text = body["result"]["content"][0]["text"]
        check(f"按工具名能查到 {workflow[0]}", "参数" in text, text[:200])

    if not run_graph:
        print("[8] 真跑图（--no-run，跳过）")
    else:
        print("[8] 真跑一张图（SD1.5 / 256px / 1 步）")
        status, body = rpc("tools/call", {
            "name": "comfy_run_graph",
            "arguments": {"graph": SD_GRAPH, "timeout": 180},
        }, 12)
        result = body["result"]
        check("跑图成功", result.get("isError") is not True, result)
        if result.get("isError") is not True:
            blocks = result["content"]
            kinds = [b["type"] for b in blocks]
            head = blocks[0]["text"]
            check("有耗时回显", "完成" in head, head[:200])
            check("有参数回显", "seed" in head and "steps" in head, head[:400])
            check("产物内联成 image", "image" in kinds, kinds)
            if "image" in kinds:
                img = next(b for b in blocks if b["type"] == "image")
                raw = base64.b64decode(img["data"])
                check(f"内联是合法 PNG（{len(raw)} 字节）",
                      raw[:8] == b"\x89PNG\r\n\x1a\n", raw[:8])
                if SAVE_DIR:
                    os.makedirs(SAVE_DIR, exist_ok=True)
                    path = os.path.join(SAVE_DIR, "mcp_inline.png")
                    with open(path, "wb") as fh:
                        fh.write(raw)
                    print(f"       已存到 {path}")
            print(f"       {head.splitlines()[0]}")

    # 第 9 段是 90% 的真实用法：直接调工作流工具（如 minimax_h3_ref2v）。
    # 这一段抓到过一个致命 bug——tools/list 列出 18 个工具，tools/call 却只认 17 个内置，
    # 工作流工具永远「没有这个工具」。不真调一次是发现不了的。
    if not workflow_to_run:
        print("[9] 工作流工具真跑（加 --workflow 才跑）")
    elif not run_graph:
        print("[9] 工作流工具真跑（--no-run，跳过）")
    else:
        print(f"[9] 工作流工具真跑（{workflow_to_run} / {duration}s）")
        uploaded = []
        for idx, rgb in enumerate([(200, 60, 60), (60, 90, 200)]):
            uri = "data:image/png;base64," + base64.b64encode(tiny_png(*rgb)).decode()
            result = call("comfy_upload_image",
                          {"source": uri, "filename": f"e2e_ref_{idx}.png"}, 20 + idx)
            text = result["content"][0]["text"]
            ok = result.get("isError") is not True
            check(f"上传参考图 {idx}", ok, text[:200])
            # 返回的是 mcp_inputs/xxx.png，端口要填这个带子目录的完整名字
            marker = text.split("目录：")[-1].split("\n")[0].strip() if ok else ""
            uploaded.append(marker)

        if all(uploaded):
            args = {"prompt": "a paper crane unfolding on a desk, soft light",
                    "ref_image_0": uploaded[0], "ref_image_1": uploaded[1],
                    "duration": duration}
            result = call(workflow_to_run, args, 30)
            check("工作流工具调得动（不是「没有这个工具」）",
                  "没有这个工具" not in json.dumps(result, ensure_ascii=False), result)
            check("跑出结果", result.get("isError") is not True,
                  json.dumps(result, ensure_ascii=False)[:300])
            if result.get("isError") is not True:
                blocks = result["content"]
                head = blocks[0]["text"]
                check("回显 prompt_id", "prompt_id" in head, head[:200])
                kinds = [b["type"] for b in blocks]
                # 这条工作流出视频：视频不该内联（单端口下塞几十 MB base64 会卡死客户端），
                # 应该给一个客户端能直接拉的绝对 URL。
                urls = [b["text"] for b in blocks
                        if b["type"] == "text" and "http://" in b["text"] and "/view?" in b["text"]]
                has_inline = "image" in kinds
                check("产物可取得（内联图 或 /view 绝对 URL）",
                      has_inline or bool(urls), kinds)
                check("大产物不内联成 base64", bool(urls) if not has_inline else True, kinds)
                if urls:
                    print(f"       {urls[0].splitlines()[0][:160]}")
                print(f"       {head.splitlines()[0]}")
        else:
            check("拿到上传后的文件名", False, uploaded)

    print("=" * 64)
    print(f"{STATUS['ok']} 通过, {STATUS['fail']} 失败")


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description="HTTP MCP 端点端到端验收")
    ap.add_argument("--url", default=os.environ.get("COMFY_URL", "http://127.0.0.1:8188"),
                    help="ComfyUI 根地址（脚本自己拼 /mcp）")
    ap.add_argument("--no-run", action="store_true", help="跳过真跑图，不占 GPU")
    ap.add_argument("--save", default="", metavar="DIR",
                    help="把第 8 段内联回来的图存到 DIR，用于人眼核对")
    ap.add_argument("--workflow", default="", metavar="TOOL",
                    help="第 9 段：真跑这个工作流工具（如 minimax_h3_ref2v）。"
                         "会自己上传两张纯色占位图当参考图，耗时几十秒到几分钟。")
    ap.add_argument("--duration", type=float, default=1.0,
                    help="第 9 段的视频时长（秒），默认 1.0，越小越省 GPU")
    args = ap.parse_args()
    SAVE_DIR = args.save
    BASE = args.url.rstrip("/") + "/mcp"
    main(run_graph=not args.no_run, workflow_to_run=args.workflow,
         duration=args.duration)
    sys.exit(1 if STATUS["fail"] else 0)
