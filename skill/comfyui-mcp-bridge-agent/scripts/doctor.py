#!/usr/bin/env python3
"""一条命令摸清这台 ComfyUI 能干什么。

只读，不提交任务、不碰 GPU、不写任何文件。只用标准库，不依赖 mcp / httpx。

    python scripts/doctor.py                    # 用 COMFY_URL 或 127.0.0.1:8188
    python scripts/doctor.py --url http://1.2.3.4:8188
    python scripts/doctor.py --json             # 给程序读

退出码：0 = 至少一条路能跑；1 = 控制面不通；2 = 通了但没有可用的路。
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request

DEFAULT_URL = "http://127.0.0.1:8188"

# /models 会把 non-model 目录也列出来，这些不是权重，汇总里要滤掉
NOT_WEIGHTS = {"configs", "custom_nodes", "user", "workflows"}

# 这几类为空才值得提醒（其余空目录只是噪音）
KEY_FOLDERS = ["checkpoints", "diffusion_models", "text_encoders", "vae"]

# 探针用的节点：能查到就说明对应能力在
PROBE_NODES = [
    ("MCPProbe", "自己连图 + 探针回传"),
    ("MCPWorkflowInput", "工作流注册成工具"),
    ("MiniMaxH3ReferenceToVideo", "MiniMax-H3 图生视频"),
    ("CheckpointLoaderSimple", "图像模型出图（混合生成第一段）"),
]


def _unicode_ok() -> bool:
    enc = (getattr(sys.stdout, "encoding", "") or "").lower().replace("-", "")
    return enc in ("utf8", "utf8mb4", "cp65001")


def _marks() -> dict:
    if _unicode_ok():
        return {"ok": "✅", "warn": "⚠️ ", "bad": "❌", "skip": "❓", "info": "·"}
    return {"ok": "[OK]", "warn": "[!] ", "bad": "[X] ", "skip": "[?] ", "info": "-"}


M = _marks()


def http_json(base: str, path: str, timeout: float):
    """GET 一个 JSON。返回 (data, error)。绝不抛异常。"""
    url = base.rstrip("/") + path
    req = urllib.request.Request(url, headers={"Accept-Encoding": "identity"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read()
        return json.loads(raw.decode("utf-8", "replace")), None
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            return None, "404 没有这个接口"
        if exc.code in (502, 503, 504):
            return None, (f"HTTP {exc.code} 网关错误 —— 通常是本机代理"
                          "（clash / 全局 http_proxy）劫持了这个端口")
        return None, f"HTTP {exc.code}"
    except urllib.error.URLError as exc:
        reason = str(exc.reason)
        if "refused" in reason.lower():
            return None, "连接被拒（ComfyUI 没起？端口不对？）"
        if "timed out" in reason.lower():
            return None, "超时（地址不可达 / 防火墙）"
        return None, reason
    except json.JSONDecodeError:
        return None, "返回不是 JSON（可能被代理劫持，返回了 HTML 错误页）"
    except TimeoutError:
        return None, "超时（地址不可达 / 防火墙拦了）"
    except Exception as exc:  # noqa: BLE001 - 自检脚本不该因任何异常退出
        return None, f"{type(exc).__name__}: {exc}"


def mcp_handshake(base: str, timeout: float):
    """走一遍 MCP 握手：initialize → tools/list。返回 (摘要, error)。

    只发标准库能发的 POST，不依赖 mcp SDK —— 这个脚本要在任何机器上直接跑。
    """
    url = base.rstrip("/") + "/mcp"
    headers = {
        "content-type": "application/json",
        "accept": "application/json, text/event-stream",
    }
    init = {
        "jsonrpc": "2.0", "id": 1, "method": "initialize",
        "params": {
            "protocolVersion": "2025-06-18",
            "capabilities": {},
            "clientInfo": {"name": "doctor", "version": "1"},
        },
    }

    def post(payload, session=None):
        hdrs = dict(headers)
        if session:
            hdrs["mcp-session-id"] = session
        req = urllib.request.Request(
            url, data=json.dumps(payload).encode("utf-8"), headers=hdrs, method="POST"
        )
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            body = resp.read()
            sid = resp.headers.get("mcp-session-id") or resp.headers.get("Mcp-Session-Id")
        return json.loads(body.decode("utf-8", "replace")), sid

    try:
        first, sid = post(init)
        result = first.get("result") or {}
        info = result.get("serverInfo") or {}

        second, _ = post({"jsonrpc": "2.0", "id": 2, "method": "tools/list"}, sid)
        tools = (second.get("result") or {}).get("tools") or []

        return {
            "server": info.get("name") or "?",
            "version": info.get("version") or "?",
            "protocol": result.get("protocolVersion") or "?",
            "tools": len(tools),
            "names": [t.get("name") for t in tools],
            "session": bool(sid),
        }, None
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            return None, "404 —— 插件没装，或版本旧到没有 /mcp 端点"
        return None, f"HTTP {exc.code}"
    except urllib.error.URLError as exc:
        reason = str(exc.reason)
        if "refused" in reason.lower():
            return None, "连接被拒（ComfyUI 没起？端口不对？）"
        return None, reason
    except json.JSONDecodeError:
        return None, "返回不是 JSON（地址少了 /mcp？打到了 Web UI？）"
    except TimeoutError:
        return None, "超时（地址不可达 / 防火墙拦了）"
    except Exception as exc:  # noqa: BLE001
        return None, f"{type(exc).__name__}: {exc}"


def probe(base: str, timeout: float) -> dict:
    """把该问的都问一遍，返回原始结果。"""
    out: dict = {"url": base, "t0": time.time()}

    t = time.time()
    ping, err = http_json(base, "/mcp/ping", timeout)
    out["bridge_ms"] = round((time.time() - t) * 1000)
    out["bridge"] = ping if ping else None
    out["bridge_error"] = err

    # MCP 端点：这才是 AI 客户端真正连的东西。控制面活着不代表它活着。
    mcp, mcp_err = mcp_handshake(base, timeout)
    out["mcp"] = mcp
    out["mcp_error"] = mcp_err

    stats, err = http_json(base, "/system_stats", timeout)
    out["system"] = stats
    out["system_error"] = err

    queue, err = http_json(base, "/queue", timeout)
    out["queue"] = queue
    out["queue_error"] = err

    flows, err = http_json(base, "/mcp/workflows", timeout)
    out["flows"] = (flows or {}).get("workflows")
    out["flow_problems"] = (flows or {}).get("problems")
    out["flows_error"] = err

    nodes = {}
    for name, _why in PROBE_NODES:
        data, err = http_json(base, f"/object_info/{name}", timeout)
        nodes[name] = (data is not None and bool(data)) if err is None else None
    out["nodes"] = nodes

    folders, err = http_json(base, "/models", timeout)
    out["model_folders_error"] = err
    inv: dict = {}
    if isinstance(folders, list):
        for folder in folders:
            files, ferr = http_json(base, f"/models/{folder}", timeout)
            if ferr is None and isinstance(files, list):
                inv[folder] = files
    out["models"] = inv

    return out


def analyse(raw: dict) -> dict:
    """从原始结果推出「能跑什么」。基于实测事实，不猜。"""
    verdicts = []
    nodes = raw.get("nodes") or {}
    models = raw.get("models") or {}
    stats = raw.get("system") or {}
    devices = (stats.get("devices") or [{}])[0]
    vram_total = devices.get("vram_total")
    vram_free = devices.get("vram_free")
    queue = raw.get("queue") or {}
    running = len(queue.get("queue_running") or [])
    pending = len(queue.get("queue_pending") or [])

    # 连不上就不要再往下推「少了什么」—— 查不到不等于没有，乱下结论会误导人去装东西
    if raw.get("bridge") is None and raw.get("system") is None:
        verdicts.append(("bad", "连不上 ComfyUI，能力无法判断。先解决连通性："
                                f"{raw.get('bridge_error') or raw.get('system_error')}"))
        if "网关" in str(raw.get("bridge_error") or ""):
            verdicts.append(("warn", "命中网关错误时先查代理：关掉 clash / 设 COMFY_HTTP_TRUST_ENV=0，"
                                     "或显式给 COMFY_PROXY"))
        return {"verdicts": verdicts, "vram_total_gib": None, "vram_free_gib": None,
                "queue": {"running": running, "pending": pending}}

    flows = raw.get("flows") or []

    # MCP 端点是客户端连通性的根：它不通，工具再多也送不到模型手里。
    if raw.get("mcp"):
        verdicts.append(("ok", f"MCP 端点可用：{raw['mcp']['tools']} 个工具，"
                               f"客户端填 {raw['url'].rstrip('/')}/mcp"))
    elif raw.get("bridge") is not None:
        verdicts.append(("bad", f"控制面在，但 MCP 端点不通：{raw.get('mcp_error')} —— "
                                "AI 客户端会一个工具都列不出来"))
    else:
        verdicts.append(("warn", f"MCP 端点无法判断：{raw.get('mcp_error')}"))

    if flows:
        names = [f.get("tool_name") or f.get("workflow") for f in flows]
        verdicts.append(("ok", f"现成工作流可跑（{len(flows)} 个）：{' / '.join(names[:6])}"))
    elif raw.get("flows_error"):
        verdicts.append(("bad", f"列不出工作流：{raw['flows_error']}"))
    else:
        verdicts.append(("warn", "没有可用的现成工作流（没配 MCPWorkflowInput 或被禁用）"))

    if nodes.get("MCPProbe") and nodes.get("MCPWorkflowInput"):
        verdicts.append(("ok", "可以自己连图：探针与工作流入口节点都在"))
    elif nodes.get("MCPProbe"):
        verdicts.append(("warn", "探针在，但没有 MCPWorkflowInput —— 连好的图存不成工具"))
    elif nodes.get("MCPProbe") is None:
        verdicts.append(("warn", "节点查不到（不是没装，是没连上 /object_info），这项无法判断"))
    else:
        verdicts.append(("bad", "没有 MCPProbe —— 动态编排这一层不可用（插件没装或版本旧）"))

    has_video_unet = any("minimax" in f.lower() for f in models.get("diffusion_models", []))
    vaes = models.get("vae", [])
    has_video_vae = any("video" in f.lower() for f in vaes)
    has_audio_vae = any("audio" in f.lower() for f in vaes)
    has_ckpt = bool(models.get("checkpoints"))
    has_te = bool(models.get("text_encoders"))

    if nodes.get("MiniMaxH3ReferenceToVideo") and has_video_unet and has_te and has_video_vae:
        verdicts.append(("ok", "MiniMax 图生视频可跑（unet + 文本编码器 + 视频 VAE 都在）"))
        if not has_audio_vae:
            verdicts.append(("warn", "缺 audio VAE —— 能出画面但没有音轨，VAEDecodeAudio 会失败"))
        if has_ckpt:
            verdicts.append(("ok", "混合生成可跑（有图像 checkpoint，可出图后直接喂视频）"))
        else:
            verdicts.append(("warn", "没有图像 checkpoint —— 混合生成的第一段没模型可用"))
    elif nodes.get("MiniMaxH3ReferenceToVideo"):
        miss = []
        if not has_video_unet:
            miss.append("diffusion_models 里没有 minimax unet")
        if not has_te:
            miss.append("text_encoders 为空")
        if not has_video_vae:
            miss.append("vae 里没有 video")
        verdicts.append(("bad", "MiniMax 节点在但模型不全：" + "；".join(miss)))
    elif nodes.get("MiniMaxH3ReferenceToVideo") is None:
        verdicts.append(("skip", "MiniMax 节点没查到（连不上 /object_info），视频能力无法判断"))
    else:
        verdicts.append(("skip", "这台机器没装 MiniMax-H3 节点，视频只能走别的模型"))

    if vram_total:
        gib = vram_total / 1024**3
        if gib < 20:
            verdicts.append(("bad", f"显存只有 {gib:.0f}GB —— 混合生成基本没戏，单段也要挑小模型"))
        elif gib < 30:
            verdicts.append(("warn", f"显存 {gib:.0f}GB —— 混合生成可能要降分辨率或拆成两次执行"))
        else:
            verdicts.append(("ok", f"显存 {gib:.0f}GB —— 够跑单段 MiniMax（实测峰值约 44GB）"))

    if running or pending:
        verdicts.append(("warn", f"队列非空：正在跑 {running} 个 / 排队 {pending} 个 —— 新任务会等"))

    return {
        "verdicts": verdicts,
        "vram_total_gib": round(vram_total / 1024**3, 1) if vram_total else None,
        "vram_free_gib": round(vram_free / 1024**3, 1) if vram_free else None,
        "queue": {"running": running, "pending": pending},
    }


def render(raw: dict, verdict: dict) -> None:
    stats = raw.get("system") or {}
    dev = (stats.get("devices") or [{}])[0]
    bridge = raw.get("bridge") or {}
    nodes = raw.get("nodes") or {}
    models = raw.get("models") or {}

    print("ComfyUI Bridge 环境自检")
    print("=" * 62)
    print(f"地址      {raw['url']}")

    if bridge:
        caps = bridge.get("capabilities") or []
        tail = f"，{len(caps)} 项能力" if caps else ""
        print(f"控制面    {M['ok']} 插件 v{bridge.get('version', '?')}，{raw.get('bridge_ms')}ms{tail}")
    else:
        err = str(raw.get("bridge_error") or "")
        print(f"控制面    {M['bad']} {err}")
        if "网关" in err:
            print("          → 代理劫持了这个端口。关掉本机全局代理，"
                  "或给 MCP server 设 COMFY_HTTP_TRUST_ENV=0 / COMFY_PROXY。")
        elif "连接被拒" in err or "超时" in err:
            print("          → ComfyUI 没起，或地址 / 端口不对。")
        else:
            print("          → 插件没装或改完没重启。控制面不存在时，生成一定不行。")
    # MCP 端点：客户端真正连的东西。和控制面是两回事，要分开报。
    mcp = raw.get("mcp")
    if mcp:
        print(f"MCP 端点  {M['ok']} {mcp['server']} v{mcp['version']} · "
              f"协议 {mcp['protocol']} · {mcp['tools']} 个工具")
        if mcp.get("session"):
            print("          客户端 URL：  " + raw["url"].rstrip("/") + "/mcp")
        else:
            print(f"          {M['warn']}握手成功但没拿到 session 头，"
                  "某些客户端会因此拒绝继续")
    else:
        err = str(raw.get("mcp_error") or "")
        print(f"MCP 端点  {M['bad']} {err}")
        if "404" in err:
            print("          → 插件版本旧到还没有 /mcp 端点，"
                  "或者你连的根本不是这个 ComfyUI。升级插件并重启。")
            print("            （如果你走的是 stdio 形态、客户端填的是 mcp_server.py，"
                  "这条不影响使用。）")
        elif "标记" in err or "JSON" in err:
            print("          → URL 少了 /mcp，打到了 Web UI。")
        else:
            print("          → 端点不通时 AI 客户端会一个工具都列不出来。")

    if stats:
        ver = stats.get("system", {}).get("comfyui_version") or "?"
        torch_v = stats.get("system", {}).get("pytorch_version") or "?"
        py_v = stats.get("system", {}).get("python_version") or "?"
        print(f"ComfyUI   {M['ok']} {ver} · torch {torch_v} · python {py_v}")
    else:
        print(f"ComfyUI   {M['bad']} {raw.get('system_error')}")

    if dev.get("vram_total"):
        total = verdict["vram_total_gib"]
        free = verdict["vram_free_gib"]
        used = round(total - free, 1)
        raw_name = dev.get("name") or "?"
        card = re.search(r"(NVIDIA\s+\S+|AMD\s+\S+|Apple\s+\S+|Intel\s+\S+)", raw_name)
        print(f"显卡      {card.group(1) if card else raw_name}")
        print(f"          显存 {used} / {total} GB 已用，剩 {free} GB")
        if free is not None and free < 2.0:
            print("          剩余很少是正常的 —— ComfyUI 不主动换出权重，"
                  "有新任务时会按需换。判断能否跑看总量，不看剩余。")
    elif stats:
        print(f"显卡      {M['warn']}没有 CUDA 设备（CPU 模式？）")

    # 完全连不上：再列队列 / 节点 / 模型只会重复同一条错误，也会让人误以为"这些都没有"
    if raw.get("bridge") is None and raw.get("system") is None:
        print()
        print("判断")
        for level, text in verdict["verdicts"]:
            print(f"  {M[level]} {text}")
        print()
        print(f"  {M['info']} 连不上时不做能力推断。「查不到」不等于「没装」，"
              "先修通再跑一次本脚本。")
        return

    q = verdict["queue"]
    if raw.get("queue") is not None:
        state = "空闲" if not (q["running"] or q["pending"]) else f"忙（{q['running']} 跑 / {q['pending']} 排）"
        print(f"队列      {M['ok']} {state}")
    else:
        print(f"队列      {M['bad']} {raw.get('queue_error')}")

    flows = raw.get("flows") or []
    print(f"工作流    {len(flows)} 个可当工具用")
    for f in flows[:8]:
        name = f.get("tool_name") or f.get("workflow")
        ports = f.get("ports") or []
        print(f"          {M['info']} {name}  ({len(ports)} 个参数)")
    if len(flows) > 8:
        print(f"          … 还有 {len(flows) - 8} 个")
    for p in (raw.get("flow_problems") or [])[:3]:
        print(f"          {M['warn']}{p.get('workflow')}: {p.get('error')}")

    print("节点")
    for name, why in PROBE_NODES:
        got = nodes.get(name)
        mark = M["ok"] if got else (M["skip"] if got is None else M["bad"])
        print(f"          {mark} {name:<28} {why}")

    if models:
        print("模型")
        usable = {k: v for k, v in models.items() if v and k not in NOT_WEIGHTS}
        empty = [d for d in KEY_FOLDERS if not models.get(d)]
        order = ["diffusion_models", "text_encoders", "vae", "checkpoints", "loras",
                 "upscale_models", "controlnet", "embeddings", "clip_vision", "model_patches"]
        for folder in order + sorted(set(usable) - set(order)):
            if folder not in usable:
                continue
            files = usable[folder]
            shown = ", ".join(files[:3]) + ("…" if len(files) > 3 else "")
            print(f"          {M['info']} {folder:<17} {len(files):>2} 个  {shown}")
        if empty:
            print(f"          {M['warn']}关键目录为空：{', '.join(empty)}")
        if not usable:
            print(f"          {M['bad']}一个权重都没有 —— 能连图但跑不了")
    elif raw.get("model_folders_error"):
        err = str(raw["model_folders_error"])
        if "404" in err:
            note = "旧版 ComfyUI 没有 /models 端点，改用 comfy_list_models 工具查"
        else:
            note = err
        print(f"模型      {M['warn']}{note}")

    print()
    print("判断")
    for level, text in verdict["verdicts"]:
        print(f"  {M[level]} {text}")

    print()
    print(f"  {M['skip']} 磁盘没查 —— 需要 SSH 上服务器 `df -h`。"
          "生成视频前务必确认，写满会中途失败。")
    print(f"  {M['info']} 详细工具用法见 references/tools.md；"
          "装不下/跑不动的实测数字见 references/limits.md")


def main() -> int:
    ap = argparse.ArgumentParser(description="ComfyUI Bridge 环境自检（只读）")
    ap.add_argument("--url", default=os.environ.get("COMFY_URL") or DEFAULT_URL,
                    help=f"ComfyUI 地址，默认取 COMFY_URL 或 {DEFAULT_URL}")
    ap.add_argument("--timeout", type=float, default=8.0, help="单请求超时秒数，默认 8")
    ap.add_argument("--json", action="store_true", help="输出机器可读的 JSON")
    args = ap.parse_args()

    raw = probe(args.url, args.timeout)
    verdict = analyse(raw)

    if args.json:
        print(json.dumps({"raw": raw, "verdict": verdict}, ensure_ascii=False, indent=2))
        return 0 if raw.get("bridge") else 1

    render(raw, verdict)

    if not raw.get("bridge"):
        return 1
    # 端点不通时 AI 客户端一个工具都拿不到，所以即使控制面能列工作流也不算"能跑"。
    # 走 stdio 形态的人在旧版插件上会吃到这个 2，属于预期（见上面的提示文字）。
    if raw.get("mcp") is None:
        return 2
    ok = any(level == "ok" for level, _ in verdict["verdicts"])
    return 0 if ok else 2


if __name__ == "__main__":
    sys.exit(main())
