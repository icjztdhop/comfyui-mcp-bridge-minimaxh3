"""MCP over HTTP：客户端只连一个端口时，协议这一层必须是对的。

测的是**协议边界**，不是"跑一张图"：

* 版本协商 —— 客户端要 2025-03-26，服务端不能硬塞自己的版本
* 通知 vs 请求 —— 无 id 的通知必须 202 且无 body，回了 body 会让客户端解析失败
* batch —— 数组请求必须回数组，长度和顺序都要对
* isError —— 工具失败要回 isError 而不是 JSON-RPC error，否则客户端当成协议错
* 会话头 —— initialize 之后每个响应都要带 Mcp-Session-Id
* 产物 —— 小图内联成 image content，视频给 URL（只有一个端口时不能塞爆响应）

运行：
    python tests/test_http_mcp.py
"""

from __future__ import annotations

import asyncio
import base64
import json
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, ".."))
sys.path.insert(0, HERE)

import _bootstrap  # noqa: E402

_bootstrap.install()

try:
    from aiohttp import web
    from aiohttp.test_utils import TestClient, TestServer
except ImportError as exc:  # pragma: no cover
    print(f"⚠️  跳过 test_http_mcp.py：{exc}")
    sys.exit(0)

from comfyui_mcp_bridge import http_mcp, tool_impl  # noqa: E402
from comfyui_mcp_bridge.tool_specs import BUILTIN_SPECS  # noqa: E402

PASSED = 0
FAILED = 0


def check(label, cond, detail=""):
    global PASSED, FAILED
    if cond:
        PASSED += 1
        print(f"  ✓ {label}")
    else:
        FAILED += 1
        print(f"  ✗ {label}  {detail}")


async def rpc(client, payload, headers=None):
    resp = await client.post("/mcp", json=payload, headers=headers or {})
    text = await resp.text()
    try:
        body = json.loads(text) if text else None
    except json.JSONDecodeError:
        body = text
    return resp, body


def req(method, params=None, id_=1):
    msg = {"jsonrpc": "2.0", "id": id_, "method": method}
    if params is not None:
        msg["params"] = params
    return msg


async def main():
    app = web.Application()
    table = web.RouteTableDef()
    http_mcp.register(table)
    app.add_routes(table)

    server = TestServer(app)
    client = TestClient(server)
    await client.start_server()
    try:
        # ---------------------------------------------------------- [1] 握手
        print("[1] initialize 与版本协商")
        resp, body = await rpc(
            client,
            req("initialize", {
                "protocolVersion": "2025-03-26",
                "capabilities": {},
                "clientInfo": {"name": "test", "version": "0"},
            }),
        )
        check("HTTP 200", resp.status == 200, resp.status)
        check("有 result", isinstance(body, dict) and "result" in body, body)
        result = body["result"]
        check("回客户端要的版本", result["protocolVersion"] == "2025-03-26",
              result["protocolVersion"])
        check("声明 tools 能力", "tools" in result["capabilities"])
        check("有 serverInfo.name", result["serverInfo"]["name"] == http_mcp.SERVER_NAME)
        check("带 Mcp-Session-Id",
              http_mcp.SESSION_HEADER in resp.headers,
              dict(resp.headers))
        session = resp.headers[http_mcp.SESSION_HEADER]
        check("session id 非空", bool(session))

        # 客户端要一个我们不认识的版本 -> 回自己的最新版，不能报错
        resp2, body2 = await rpc(
            client, req("initialize", {"protocolVersion": "1999-01-01", "capabilities": {}})
        )
        check("不认识的版本降级到最新",
              body2["result"]["protocolVersion"] == http_mcp.PROTOCOL_VERSIONS[0],
              body2["result"]["protocolVersion"])

        # ---------------------------------------------------------- [2] 通知
        print("[2] 通知不能有 body")
        resp3 = await client.post(
            "/mcp", json={"jsonrpc": "2.0", "method": "notifications/initialized"}
        )
        check("通知返回 202", resp3.status == 202, resp3.status)
        check("通知 body 为空", (await resp3.text()) == "")
        check("通知也带 session 头", http_mcp.SESSION_HEADER in resp3.headers)

        # ---------------------------------------------------------- [3] 工具表
        print("[3] tools/list")
        resp4, body4 = await rpc(client, req("tools/list", {}))
        tools = body4["result"]["tools"]
        check("HTTP 200", resp4.status == 200)
        names = [t["name"] for t in tools]
        check(f"至少 {len(BUILTIN_SPECS)} 个内置工具", len(tools) >= len(BUILTIN_SPECS),
              len(tools))
        check("内置工具都在", all(s["name"] in names for s in BUILTIN_SPECS))
        check("名字不重复", len(set(names)) == len(names))
        check("每个都有 description", all(t.get("description") for t in tools))
        check("每个都有 inputSchema",
              all(isinstance(t.get("inputSchema"), dict) for t in tools))
        rg = next(t for t in tools if t["name"] == "comfy_run_graph")
        check("run_graph 有 graph 参数", "graph" in rg["inputSchema"]["properties"])
        check("run_graph 有 prompt_id 参数",
              "prompt_id" in rg["inputSchema"]["properties"])
        print(f"      （共 {len(tools)} 个：{len(BUILTIN_SPECS)} 内置 + "
              f"{len(tools) - len(BUILTIN_SPECS)} 工作流）")

        # ---------------------------------------------------------- [4] 未知方法/工具
        print("[4] 错误要分清是协议错还是工具错")
        resp5, body5 = await rpc(client, req("no/such/method", {}))
        check("未知方法 -> JSON-RPC error",
              "error" in body5 and body5["error"]["code"] == http_mcp.METHOD_NOT_FOUND,
              body5)

        resp6, body6 = await rpc(
            client, req("tools/call", {"name": "comfy_does_not_exist", "arguments": {}})
        )
        check("未知工具 -> result + isError（不是协议错）",
              "result" in body6 and body6["result"].get("isError") is True, body6)
        check("未知工具给可读文本",
              "没有这个工具" in body6["result"]["content"][0]["text"],
              body6["result"]["content"])

        resp7, body7 = await rpc(client, req("tools/call", {"name": "comfy_describe_workflow",
                                                           "arguments": {}}))
        check("缺必填参数 -> isError",
              body7["result"].get("isError") is True, body7)
        check("缺参数时说明缺什么",
              "workflow" in body7["result"]["content"][0]["text"],
              body7["result"]["content"][0]["text"])

        # ---------------------------------------------------------- [5] batch
        print("[5] batch 请求")
        resp8, body8 = await rpc(client, [req("ping", {}, 1), req("ping", {}, 2)])
        check("batch 回数组", isinstance(body8, list), type(body8))
        check("batch 长度一致", len(body8) == 2, body8)
        check("batch id 顺序一致", [b["id"] for b in body8] == [1, 2], body8)

        # ---------------------------------------------------------- [6] 坏请求
        print("[6] 坏请求")
        resp9 = await client.post("/mcp", data="not json",
                                  headers={"content-type": "application/json"})
        check("非法 JSON -> 400", resp9.status == 400, resp9.status)

        resp10, body10 = await rpc(client, {"jsonrpc": "1.0", "id": 1, "method": "ping"})
        check("jsonrpc 不是 2.0 -> error",
              body10.get("error", {}).get("code") == http_mcp.INVALID_REQUEST, body10)

        resp11, body11 = await rpc(client, {"jsonrpc": "2.0", "id": 1})
        check("缺 method 且无 result -> 不回包", body11 is None, body11)

        # ---------------------------------------------------------- [7] GET / DELETE
        print("[7] GET 自述与 DELETE 结束会话")
        resp12 = await client.get("/mcp")
        info = await resp12.json()
        check("GET 返回 200", resp12.status == 200)
        check("自述里有工具数", isinstance(info.get("tools"), int))
        check("明确说明不推 SSE", "不提供 SSE" in info.get("note", ""), info.get("note"))

        resp13 = await client.delete("/mcp", headers={http_mcp.SESSION_HEADER: session})
        closed = await resp13.json()
        check("DELETE 关闭已知会话", closed.get("closed") is True, closed)
        resp14 = await client.delete("/mcp", headers={http_mcp.SESSION_HEADER: "ghost"})
        check("DELETE 未知会话不报错",
              (await resp14.json()).get("closed") is False)

        # ---------------------------------------------------------- [8] 产物内联
        print("[8] 产物：小文件内联，大文件给 URL")
        original = tool_impl.call_tool
        original_read = tool_impl._read_output

        small_png = b"\x89PNG\r\n\x1a\n" + b"0" * 100
        big_mp4 = b"\x00" * (http_mcp.INLINE_MAX_BYTES + 1)

        async def fake_call(name, args):
            return tool_impl.ToolResult(
                text="done",
                outputs=[
                    {"filename": "a.png", "kind": "image", "url": "/view?filename=a.png"},
                    {"filename": "b.mp4", "kind": "video", "url": "/view?filename=b.mp4"},
                ],
            )

        def fake_read(item):
            return small_png if item["filename"].endswith(".png") else big_mp4

        tool_impl.call_tool = fake_call
        tool_impl._read_output = fake_read
        try:
            resp15, body15 = await rpc(
                client, req("tools/call", {"name": "comfy_list_workflows", "arguments": {}})
            )
            content = body15["result"]["content"]
            kinds = [c["type"] for c in content]
            check("有 text 块", "text" in kinds, kinds)
            check("小图内联成 image", "image" in kinds, kinds)
            img = next(c for c in content if c["type"] == "image")
            check("内联图是 base64",
                  base64.b64decode(img["data"]) == small_png)
            check("内联图带 mimeType", img.get("mimeType") == "image/png", img.get("mimeType"))
            check("大视频不内联", "video" not in kinds, kinds)
            video_text = next(c["text"] for c in content
                              if c["type"] == "text" and ".mp4" in c.get("text", ""))
            check("视频给绝对 URL", "http://" in video_text and "/view?" in video_text,
                  video_text)
            check("视频标注大小", "MB" in video_text, video_text)
        finally:
            tool_impl.call_tool = original
            tool_impl._read_output = original_read

        # ---------------------------------------------------------- [9] 工具集完整
        print("[9] 分发器与 schema 对得上")
        spec_names = {s["name"] for s in BUILTIN_SPECS}
        impl_names = set(tool_impl.DISPATCH)
        missing = spec_names - impl_names
        extra = impl_names - spec_names
        check("每个 schema 都有实现", not missing, f"缺实现: {missing}")
        check("没有多余的实现", not extra, f"多出来: {extra}")

        # ------------------------------------------------- [10] 插件内 object_info 要带 outputs
        #
        # 真机上踩过：插件内校验说「CheckpointLoaderSimple 只有 0 个输出」，
        # 因为 build_object_info() 当初只为 UI→API 转换服务，只挑 input。
        # 而图校验要看输出槽位——["1", 2] 合不合法取决于节点有几个输出。
        print("[10] 插件内 object_info 必须含输出槽位")
        import types as pytypes

        from comfyui_mcp_bridge import graph_convert

        class _FakeLoader:
            RETURN_TYPES = ("MODEL", "CLIP", "VAE")
            RETURN_NAMES = ("MODEL", "CLIP", "VAE")

            @classmethod
            def INPUT_TYPES(cls):
                return {"required": {"ckpt_name": (["a.safetensors"],)}}

        class _FakeSaver:
            RETURN_TYPES = ()
            OUTPUT_NODE = True

            @classmethod
            def INPUT_TYPES(cls):
                return {"required": {"images": ("IMAGE",)}}

        fake_nodes = pytypes.ModuleType("nodes")
        fake_nodes.NODE_CLASS_MAPPINGS = {
            "CheckpointLoaderSimple": _FakeLoader,
            "SaveImage": _FakeSaver,
        }
        saved = sys.modules.get("nodes")
        sys.modules["nodes"] = fake_nodes
        try:
            info = graph_convert.build_object_info()
        finally:
            if saved is None:
                sys.modules.pop("nodes", None)
            else:
                sys.modules["nodes"] = saved

        loader = info.get("CheckpointLoaderSimple") or {}
        check("有 output 字段", "output" in loader, list(loader))
        check("output 是 3 个槽位", loader.get("output") == ["MODEL", "CLIP", "VAE"],
              loader.get("output"))
        check("output_name 跟着 RETURN_NAMES",
              loader.get("output_name") == ["MODEL", "CLIP", "VAE"], loader.get("output_name"))
        check("非输出节点标 false", loader.get("output_node") is False,
              loader.get("output_node"))
        saver = info.get("SaveImage") or {}
        check("输出节点标 true", saver.get("output_node") is True, saver.get("output_node"))
        check("input 仍然保留", "input" in loader and "input_order" in loader)

        # ------------------------------------------- [11] 入队要兼容三种 validate_prompt
        #
        # 真机上这条连撞两次：先是没有 get_running_queue，后是
        # "missing 1 required positional argument: 'partial_execution_list'"。
        # validate_prompt 在各版本间是 (prompt) / (prompt_id, prompt) /
        # async (prompt_id, prompt, partial_execution_list) 三种。
        # 按位置猜一定漏，所以按**参数名**适配——这里把三种都跑一遍。
        print("[11] validate_prompt 三种签名都要能入队")
        import types as pytypes
        from types import SimpleNamespace

        from comfyui_mcp_bridge import routes as bridge_routes

        class _FakeQueue:
            def __init__(self):
                self.items = []

            def put(self, item):
                self.items.append(item)

        async def run_case(validate, label, sensitive=False, partial_seen=None):
            queue = _FakeQueue()
            instance = SimpleNamespace(number=10, prompt_queue=queue)
            server_mod = pytypes.ModuleType("server")
            server_mod.PromptServer = SimpleNamespace(instance=instance)
            exec_mod = pytypes.ModuleType("execution")
            exec_mod.validate_prompt = validate
            if sensitive:
                # 有这个常量说明是新版：队列项多一个 sensitive 字典
                exec_mod.SENSITIVE_EXTRA_DATA_KEYS = {"auth_token"}
            saved = {k: sys.modules.get(k) for k in ("server", "execution")}
            sys.modules["server"] = server_mod
            sys.modules["execution"] = exec_mod
            try:
                pid, num = await bridge_routes._enqueue(
                    {"1": {"class_type": "X", "inputs": {}}}, "cid"
                )
            finally:
                for key, value in saved.items():
                    if value is None:
                        sys.modules.pop(key, None)
                    else:
                        sys.modules[key] = value
            item = queue.items[0] if queue.items else ()
            want = 6 if sensitive else 5
            check(label, bool(pid) and num == 10 and len(item) == want,
                  f"pid={pid} num={num} 队列项长度={len(item)}（期望 {want}）")
            if partial_seen is not None:
                check(f"{label}：partial_execution_list 传 None",
                      partial_seen.get("value", "missing") is None,
                      partial_seen.get("value", "missing"))

        def v_old(prompt):
            return (True, None, [], {})

        def v_mid(prompt_id, prompt):
            return (True, None, [], {})

        def v_new(prompt_id, prompt, partial_execution_list):
            seen["value"] = partial_execution_list
            return (True, None, [], {})

        seen: dict = {}
        await run_case(v_old, "老版 sync(prompt)")
        await run_case(v_mid, "中间版 sync(prompt_id, prompt)")
        await run_case(v_new, "新版 (prompt_id, prompt, partial_execution_list)", partial_seen=seen)
        await run_case(v_new, "新版 + 6 元组队列项", sensitive=True)

        # ------------------------------------ [12] 工作流工具必须真的调得到
        #
        # 真机上踩过：tools/list 列出 18 个（17 内置 + minimax_h3_ref2v），
        # 但 tools/call 调 minimax_h3_ref2v 回「没有这个工具」——
        # 因为分发只查了 tool_impl.DISPATCH。列表和分发必须共用一份索引。
        print("[12] 工作流工具名要能分发到 run_workflow")
        fake = {
            "minimax_h3_ref2v": {
                "workflow": "MiniMax_H3_mcp.json",
                "description": "假工作流",
                "input_schema": {"type": "object", "properties": {"prompt": {"type": "string"}}},
            }
        }
        captured: dict = {}

        async def fake_run_workflow(args):
            captured.update(args)
            return tool_impl.ToolResult("跑完了", [], is_error=False)

        original_index = http_mcp._workflow_index
        original_run = tool_impl.run_workflow
        http_mcp._workflow_index = lambda: fake
        tool_impl.run_workflow = fake_run_workflow
        try:
            resp, body = await rpc(
                client,
                req("tools/call", {
                    "name": "minimax_h3_ref2v",
                    "arguments": {"prompt": "一只猫", "duration": 2, "wait": False},
                }, id_=90),
            )
            check("工作流工具调得动", resp.status == 200
                  and body.get("result", {}).get("isError") is not True, body)
            check("转成 run_workflow 的 workflow 参数",
                  captured.get("workflow") == "MiniMax_H3_mcp.json", captured.get("workflow"))
            # 端口参数必须落在 inputs 里：run_workflow 只从 inputs 取值，
            # 平铺在顶层的话参数会被静默丢掉（这个坑差点也踩上）。
            check("端口参数装进 inputs",
                  captured.get("inputs") == {"prompt": "一只猫", "duration": 2},
                  captured.get("inputs"))
            check("wait 不被塞进 inputs", "wait" not in (captured.get("inputs") or {}))
            check("wait=false 透传", captured.get("wait") is False, captured.get("wait"))

            resp, body = await rpc(
                client, req("tools/call", {"name": "没有这个", "arguments": {}}, id_=91)
            )
            text = body["result"]["content"][0]["text"]
            check("未知工具列出可用工作流工具",
                  body["result"].get("isError") is True and "minimax_h3_ref2v" in text, text[:160])
        finally:
            http_mcp._workflow_index = original_index
            tool_impl.run_workflow = original_run
    finally:
        await client.close()


if __name__ == "__main__":
    print("=" * 60)
    print("MCP over HTTP 协议测试")
    print("=" * 60)
    asyncio.run(main())
    print()
    print("-" * 60)
    print(f"{PASSED} 通过, {FAILED} 失败")
    if FAILED:
        print("❌ 有失败")
        sys.exit(1)
    print("✅ 全部通过")
