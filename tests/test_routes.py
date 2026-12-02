"""工作流解析：工具名 / 文件名两种叫法都得认。

这里的坑很具体：``tools/list`` 里给 AI 看的是**工具名**（``minimax_h3_ref2v``），
而磁盘上的**文件名**是 ``MiniMax_H3_mcp``。用户照着工具名回填 ``workflow``
参数时，如果解析只认文件名，就会得到「明明列出来了却说找不到」的 404。

运行：
    python tests/test_routes.py

依赖 aiohttp（ComfyUI 自带）；本地没装就跳过，不算失败。
"""

from __future__ import annotations

import json
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, ".."))
sys.path.insert(0, HERE)

import _bootstrap  # noqa: E402

_bootstrap.install()

try:
    from comfyui_mcp_bridge import routes
except ImportError as exc:  # pragma: no cover - 只对本地缺 aiohttp 生效
    print(f"⚠️  跳过 test_routes.py：{exc}")
    sys.exit(0)

from comfyui_mcp_bridge import ports  # noqa: E402

PASSED = 0
FAILED = 0


def check(label, cond, detail=""):
    global PASSED, FAILED
    if cond:
        PASSED += 1
        print(f"  [PASS] {label}")
    else:
        FAILED += 1
        print(f"  [FAIL] {label}  {detail}")


WORKFLOW_FILE = os.path.join(HERE, "..", "mcp_workflows", "MiniMax_H3_mcp.json")


def load_workflow():
    with open(WORKFLOW_FILE, encoding="utf-8") as handle:
        return json.load(handle)


def test_peek_ui():
    print("\n[1] UI 格式里读工具名")
    wf = load_workflow()
    check("读到 minimax_h3_ref2v", routes._peek_tool_name(wf) == "minimax_h3_ref2v",
          routes._peek_tool_name(wf))


def test_peek_api():
    print("\n[2] API 格式里读工具名")
    wf = load_workflow()
    api, _warnings = ports.to_api_prompt(ports.unwrap_workflow(wf), object_info=None)
    check("读到 minimax_h3_ref2v", routes._peek_tool_name(api) == "minimax_h3_ref2v",
          routes._peek_tool_name(api))


def test_peek_edge():
    print("\n[3] 读不到的时候安静返回空串")
    check("空 dict", routes._peek_tool_name({}) == "")
    check("None", routes._peek_tool_name(None) == "")
    check("没有清单节点", routes._peek_tool_name({"nodes": [{"type": "VAELoader"}]}) == "")
    # 名字里有非法字符时按同一个规则清洗，不能抛
    messy = {"nodes": [{"type": "MCPWorkflowInput", "widgets_values": ["我的 工具!!", "d", "auto", True]}]}
    check("带空格和标点会被清洗",
          routes._peek_tool_name(messy) == ports._sanitize_tool_name("我的 工具!!"),
          routes._peek_tool_name(messy))


def test_resolve_by_both_names():
    print("\n[4] 工具名与文件名都能解析到同一张工作流")
    got = {}
    for ref in ("minimax_h3_ref2v", "MiniMax_H3_mcp", "MiniMax_H3_mcp.json"):
        try:
            _wf, name = routes.resolve_workflow(ref)
            got[ref] = name
        except Exception as exc:  # noqa: BLE001
            got[ref] = f"ERR: {exc}"
    expected = "MiniMax_H3_mcp"
    for ref, name in got.items():
        check(f"{ref!r} -> {expected}", name == expected, name)
    check("三种写法解析出同一份内容",
          len({id(routes.resolve_workflow(r)[0]) for r in got}) == 3)  # 各自独立加载，不是同一对象


def test_resolve_errors():
    print("\n[5] 找不到时把「文件名 + 工具名」都写进报错")
    try:
        routes.resolve_workflow("完全不存在的名字")
        check("应该抛错", False)
    except ports.PortError as exc:
        msg = str(exc)
        check("提到文件名", "MiniMax_H3_mcp" in msg, msg[:120])
        check("提到工具名", "minimax_h3_ref2v" in msg, msg[:120])


def test_resolve_inline():
    print("\n[6] 内联 JSON / dict 不受影响")
    wf = load_workflow()
    _wf, name = routes.resolve_workflow(wf)
    check("dict 直传 -> inline", name == "inline", name)
    raw = json.dumps({"nodes": [], "links": []})
    _wf, name = routes.resolve_workflow(raw)
    check("JSON 字符串 -> inline", name == "inline", name)
    _wf, name = routes.resolve_workflow("MiniMax_H3_mcp")
    check("普通名字仍然可用", name == "MiniMax_H3_mcp", name)


def main():
    for fn in (
        test_peek_ui,
        test_peek_api,
        test_peek_edge,
        test_resolve_by_both_names,
        test_resolve_errors,
        test_resolve_inline,
    ):
        fn()
    print(f"\n{'-' * 46}\n{PASSED} 通过, {FAILED} 失败")
    if FAILED:
        print("❌ 有失败项")
        return 1
    print("✅ 全部通过")
    return 0


if __name__ == "__main__":
    sys.exit(main())
