"""UI -> API 转换：用仓库自带工作流做真实校验，再用合成小图覆盖边界情况。

运行：
    python tests/test_convert.py
"""

from __future__ import annotations

import io
import json
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, ".."))
sys.path.insert(0, HERE)

import _bootstrap  # noqa: E402

_bootstrap.install()

from comfyui_mcp_bridge.graph_convert import (  # noqa: E402
    ConversionError,
    is_api_format,
    to_api_prompt,
)

WF = os.path.join(HERE, "..", "mcp_workflows", "MiniMax_H3_mcp.json")

FAILED = []


def check(label, condition, detail=""):
    status = "PASS" if condition else "FAIL"
    print(f"  [{status}] {label}" + (f"  -> {detail}" if detail else ""))
    if not condition:
        FAILED.append(label)


def main() -> int:
    with io.open(WF, encoding="utf-8") as fh:
        workflow = json.load(fh)

    print(f"源工作流: {os.path.relpath(WF)}")
    check("识别为 UI 格式", not is_api_format(workflow))

    api, warnings = to_api_prompt(workflow)
    print(f"转换出 {len(api)} 个节点，{len(warnings)} 条警告")
    for w in warnings:
        print("  ! " + w)

    print("\n--- 结构校验 ---")
    check("节点数为 34", len(api) == 34, str(len(api)))
    check("每个节点都有 class_type", all("class_type" in n for n in api.values()))
    check("每个节点都有 inputs", all(isinstance(n.get("inputs"), dict) for n in api.values()))
    check("无转换警告", not warnings, str(warnings))

    n136 = api.get("136", {}).get("inputs", {})
    print("\n--- MiniMaxH3ReferenceToVideo (136) 输入 ---")
    for k in sorted(n136):
        print(f"    {k} = {json.dumps(n136[k], ensure_ascii=False)[:70]}")

    print("\n--- 动态输入组（点路径键，Autogrow 关键坑）---")
    check("ref_images.ref_image_0 是点路径键", "ref_images.ref_image_0" in n136)
    check(
        "ref_image_0 指向 MCPImageInput 137",
        n136.get("ref_images.ref_image_0") == ["137", 0],
        json.dumps(n136.get("ref_images.ref_image_0")),
    )
    check(
        "ref_image_7 指向 MCPImageInput 152",
        n136.get("ref_images.ref_image_7") == ["152", 0],
        json.dumps(n136.get("ref_images.ref_image_7")),
    )
    check("未连线的 ref_image_8 不出现", "ref_images.ref_image_8" not in n136)
    check("没有生成下划线式错误键 ref_images_0", "ref_images_0" not in n136)
    check("没有生成嵌套 dict", not isinstance(n136.get("ref_images"), dict))

    print("\n--- widget 提升为插槽 ---")
    check("prompt 来自 138 号文本节点", n136.get("prompt") == ["138", 0])
    check("width 来自 115 ResolutionSelector slot0", n136.get("width") == ["115", 0])
    check("height 来自 115 ResolutionSelector slot1", n136.get("height") == ["115", 1])
    check("length 来自 131 数学表达式 slot1", n136.get("length") == ["131", 1])
    check("ref_image_size 保持字面值", n136.get("ref_image_size") == "match")

    n124 = api.get("124", {}).get("inputs", {})
    check("BasicScheduler.steps 提升为引用 142", n124.get("steps") == ["142", 0])
    check("BasicScheduler.scheduler 仍是字面值", n124.get("scheduler") == "simple")
    check("BasicScheduler.denoise 仍是字面值", n124.get("denoise") == 1)
    check("BasicScheduler.model 引用 127", n124.get("model") == ["127", 0])

    n131 = api.get("131", {}).get("inputs", {})
    check("ComfyMathExpression values.a 点路径", n131.get("values.a") == ["132", 0])
    check("未连线的 values.b 不出现", "values.b" not in n131)
    check(
        "expression 字面值保留",
        isinstance(n131.get("expression"), str) and "round" in n131["expression"],
    )

    print("\n--- MCP 端口节点的 widget 落值 ---")
    n137 = api.get("137", {}).get("inputs", {})
    check("MCPImageInput.name 保留", n137.get("name") == "ref_image_0")
    check("MCPImageInput.fallback 保留", isinstance(n137.get("fallback"), str))
    check("MCPImageInput.required_port 是布尔", n137.get("required_port") is True)
    n138 = api.get("138", {}).get("inputs", {})
    check("MCPTextInput.value 是字符串", isinstance(n138.get("value"), str))

    n129 = api.get("129", {}).get("inputs", {})
    check("RandomNoise.noise_seed 提升为引用 154", n129.get("noise_seed") == ["154", 0])

    n141 = api.get("141", {}).get("inputs", {})
    check("Switch.on_false 引用 127", n141.get("on_false") == ["127", 0])
    check("Switch.on_true 引用 145", n141.get("on_true") == ["145", 0])
    check("Switch.switch 提升为引用 146", n141.get("switch") == ["146", 0])

    n92 = api.get("92", {}).get("inputs", {})
    check("SaveVideo.video 引用 130", n92.get("video") == ["130", 0])
    check("SaveVideo.filename_prefix 保留", n92.get("filename_prefix") == "video/MiniMax_H3")
    check("SaveVideo 点路径 widget 保留", n92.get("format.codec") == "auto", json.dumps(n92))

    print("\n--- _meta 标题 ---")
    check(
        "带 title 的节点写入 _meta",
        api.get("141", {}).get("_meta", {}).get("title") == "If/Else Switch (model)",
        json.dumps(api.get("141", {}).get("_meta")),
    )

    print("\n--- 幂等性：API 格式再进一次应原样返回 ---")
    api2, _w2 = to_api_prompt(api)
    check("API 格式被识别", is_api_format(api))
    check("二次转换结果一致", api2 == api)

    print("\n--- 合成图：bypass / mute / Reroute / Note ---")
    synth = {
        "nodes": [
            {
                "id": 1,
                "type": "LoadImage",
                "mode": 0,
                "outputs": [{"type": "IMAGE"}],
                "widgets_values": ["a.png", "image"],
            },
            {
                "id": 2,
                "type": "Reroute",
                "mode": 0,
                "inputs": [{"name": "", "type": "*", "link": 10}],
                "outputs": [{"type": "IMAGE"}],
            },
            {
                "id": 3,
                "type": "ImageScale",
                "mode": 4,  # bypass
                "inputs": [
                    {"name": "image", "type": "IMAGE", "link": 11},
                    {"name": "width", "type": "INT", "widget": {"name": "width"}, "link": None},
                ],
                "outputs": [{"type": "IMAGE"}],
                "widgets_values": [1024],
            },
            {
                "id": 4,
                "type": "PreviewImage",
                "mode": 0,
                "inputs": [{"name": "images", "type": "IMAGE", "link": 12}],
                "widgets_values": [],
            },
            {"id": 5, "type": "Note", "mode": 0, "widgets_values": ["说明文字"]},
            {
                "id": 6,
                "type": "MCPTextInput",
                "mode": 0,
                "inputs": [
                    {"name": "name", "type": "STRING", "widget": {"name": "name"}, "link": None},
                    {"name": "value", "type": "STRING", "widget": {"name": "value"}, "link": None},
                    {
                        "name": "required_port",
                        "type": "BOOLEAN",
                        "widget": {"name": "required_port"},
                        "link": None,
                    },
                ],
                "outputs": [{"type": "STRING"}],
                "widgets_values": ["prompt", "hello", True],
            },
            {
                "id": 7,
                "type": "PreviewImage",
                "mode": 2,  # mute
                "inputs": [{"name": "images", "type": "IMAGE", "link": None}],
            },
        ],
        "links": [
            [10, 1, 0, 2, 0, "IMAGE"],
            [11, 2, 0, 3, 0, "IMAGE"],
            [12, 3, 0, 4, 0, "IMAGE"],
        ],
    }
    # 老格式（只有 widgets_values 列表）需要 object_info 才能把位置值映射回名字，
    # 这里显式给一个最小 spec，模拟 ComfyUI 运行时的 build_object_info()
    object_info = {
        "MCPTextInput": {
            "input": {
                "required": {
                    "name": ["STRING", {}],
                    "value": ["STRING", {"multiline": True}],
                },
                "optional": {"required_port": ["BOOLEAN", {}]},
            },
            "input_order": {
                "required": ["name", "value"],
                "optional": ["required_port"],
            },
        }
    }
    sapi, _sw = to_api_prompt(synth, object_info=object_info)
    check("Note 被丢弃", "5" not in sapi)
    check("mute 节点被丢弃", "7" not in sapi)
    check(
        "Reroute 被透传（4 的上游直接是 1）",
        sapi["4"]["inputs"]["images"] == ["1", 0],
        json.dumps(sapi["4"]["inputs"]),
    )
    check("bypass 节点本身被丢弃", "3" not in sapi)
    check(
        "MCPTextInput 三件套落值",
        sapi["6"]["inputs"] == {"name": "prompt", "value": "hello", "required_port": True},
        json.dumps(sapi["6"]["inputs"], ensure_ascii=False),
    )
    check("合成图共 3 个节点", len(sapi) == 3, str(sorted(sapi)))

    print("\n--- 异常输入 ---")
    try:
        to_api_prompt({"nodes": []})
        check("空图报错", False)
    except ConversionError as exc:
        check("空图报错", True, str(exc)[:50])

    api_wrapped, _ = to_api_prompt({"prompt": api})
    check("支持 {prompt: ...} 包裹", api_wrapped == api)

    print()
    if FAILED:
        print(f"❌ {len(FAILED)} 项失败: {FAILED}")
        return 1
    print("✅ 全部通过")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
