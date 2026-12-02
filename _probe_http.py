"""模拟一个真实 MCP 客户端，走完整的 HTTP 会话，验证真机可用。"""
import json
import urllib.request

BASE = "http://103.71.69.203:8188/mcp"
OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))
SESSION = {"id": None}


def rpc(method, params=None, msg_id=1, notify=False):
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
    with OPENER.open(req, timeout=120) as resp:
        sid = resp.headers.get("Mcp-Session-Id")
        if sid:
            SESSION["id"] = sid
        raw = resp.read().decode("utf-8", "replace")
        return resp.status, (json.loads(raw) if raw else None)


ok = fail = 0


def check(label, cond, detail=""):
    global ok, fail
    if cond:
        ok += 1
        print(f"  [OK] {label}")
    else:
        fail += 1
        print(f"  [FAIL] {label}  {str(detail)[:300]}")


print("=" * 64)
print("[1] initialize")
status, body = rpc("initialize", {
    "protocolVersion": "2025-06-18",
    "capabilities": {},
    "clientInfo": {"name": "probe", "version": "0"},
})
check(f"HTTP {status}", status == 200)
res = body["result"]
check("协议版本", res["protocolVersion"] == "2025-06-18", res.get("protocolVersion"))
check("声明 tools", "tools" in res["capabilities"])
check("拿到 session", bool(SESSION["id"]), SESSION)
check("有 instructions", bool(res.get("instructions")))

print("[2] notifications/initialized")
status, body = rpc("notifications/initialized", notify=True)
check(f"202 且无 body（{status}）", status == 202 and body is None, body)

print("[3] tools/list")
status, body = rpc("tools/list", {}, 2)
tools = body["result"]["tools"]
names = [t["name"] for t in tools]
check(f"共 {len(tools)} 个工具", len(tools) == 18, len(tools))
check("有 17 个内置", len([n for n in names if n.startswith("comfy_")]) == 17)
check("有工作流工具 minimax_h3_ref2v", "minimax_h3_ref2v" in names, names)
wf = next((t for t in tools if t["name"] == "minimax_h3_ref2v"), None)
if wf:
    props = sorted((wf["inputSchema"].get("properties") or {}))
    check(f"工作流参数表 {props}", "prompt" in props and len(props) >= 5, props)
    print(f"       必填: {wf['inputSchema'].get('required')}")

print("[4] tools/call 只读工具")
status, body = rpc("tools/call", {"name": "comfy_queue_status", "arguments": {}}, 3)
text = body["result"]["content"][0]["text"]
check("队列状态能读", "队列" in text or "跑" in text, text[:120])
print(f"       {text.splitlines()[0]}")

status, body = rpc("tools/call", {"name": "comfy_list_models", "arguments": {"kind": "diffusion_models"}}, 4)
text = body["result"]["content"][0]["text"]
check("模型清单能读", "minimax" in text.lower(), text[:200])
check("模型清单是 JSON", text.lstrip().startswith("{"))

status, body = rpc("tools/call", {
    "name": "comfy_node_catalog",
    "arguments": {"query": "KSampler", "limit": 3},
}, 5)
text = body["result"]["content"][0]["text"]
check("节点字典能查", "KSampler" in text, text[:150])

print("[5] 校验：坏图必须被拦住，且说人话")
status, body = rpc("tools/call", {
    "name": "comfy_validate_graph",
    "arguments": {"graph": {"1": {"class_type": "NoSuchNode", "inputs": {}}}},
}, 6)
result = body["result"]
check("坏图 isError=true", result.get("isError") is True, result)
bad_text = result["content"][0]["text"]
check("点名不存在的节点", "NoSuchNode" in bad_text, bad_text[:200])
print(f"       {bad_text.splitlines()[0]}")

print("[6] 协议错误与工具错误的区分")
status, body = rpc("no/such/method", {}, 7)
check("未知方法 -> JSON-RPC error", body.get("error", {}).get("code") == -32601, body)
status, body = rpc("tools/call", {"name": "comfy_nope", "arguments": {}}, 8)
check("未知工具 -> result.isError", body["result"].get("isError") is True, body)

print("[7] 工作流工具")
status, body = rpc("tools/call", {"name": "comfy_list_workflows", "arguments": {}}, 9)
text = body["result"]["content"][0]["text"]
check("列出工作流", "minimax_h3_ref2v" in text, text[:200])
print(f"       {text.splitlines()[0]}")

status, body = rpc("tools/call", {
    "name": "comfy_describe_workflow", "arguments": {"workflow": "minimax_h3_ref2v"}
}, 10)
text = body["result"]["content"][0]["text"]
check("按工具名能查到（不只是文件名）", "参数" in text and "prompt" in text, text[:200])

status, body = rpc("tools/call", {"name": "comfy_list_input_images", "arguments": {}}, 11)
check("素材目录能列", body["result"].get("isError") is not True)

print("[8] 真跑一张图（SD1.5，1 步，验证产物内联）")
graph = {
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
status, body = rpc("tools/call", {
    "name": "comfy_run_graph", "arguments": {"graph": graph, "timeout": 180}
}, 12)
result = body["result"]
check("跑图成功（isError=false）", result.get("isError") is not True, result)
blocks = result["content"]
kinds = [b["type"] for b in blocks]
first_text = blocks[0]["text"]
check("有耗时回显", "完成" in first_text, first_text[:200])
check("有参数回显", "seed" in first_text and "steps" in first_text, first_text[:400])
check("产物内联成 image", "image" in kinds, kinds)
if "image" in kinds:
    import base64
    img = next(b for b in blocks if b["type"] == "image")
    raw = base64.b64decode(img["data"])
    check(f"内联是合法 PNG（{len(raw)} 字节）", raw[:8] == b"\x89PNG\r\n\x1a\n", raw[:8])
print(f"       {first_text.splitlines()[0]}")

print("=" * 64)
print(f"{ok} 通过, {fail} 失败")
raise SystemExit(1 if fail else 0)
