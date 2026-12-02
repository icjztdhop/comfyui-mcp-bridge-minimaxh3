"""端到端验证 mcp_workflows/MiniMax_H3_mcp.json：端口扫描 + 参数注入 + 可选支路摘除。

运行：
    python tests/test_ports.py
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

from comfyui_mcp_bridge.ports import (  # noqa: E402
    PortError,
    apply_inputs,
    scan_workflow,
)

WF = os.path.join(HERE, "..", "mcp_workflows", "MiniMax_H3_mcp.json")

# 工作流里的固定节点 ID（改工作流时同步改这里，断言才有意义）
N_H3 = "136"
N_TEXT = "138"
N_IMG_REQUIRED = ["137", "139"]
N_IMG_OPTIONAL = [f"{i}" for i in range(147, 153)]  # ref_image_2..7
N_FLOAT = "132"
N_BOOL = "146"
N_SWITCH = "141"
N_RES = "115"
N_SAVE = "92"

FAILED = []


def check(label, condition, detail=""):
    status = "PASS" if condition else "FAIL"
    print(f"  [{status}] {label}" + (f"  -> {detail}" if detail else ""))
    if not condition:
        FAILED.append(label)


def expect_raises(label, exc_type, fn):
    try:
        fn()
    except exc_type as exc:
        check(label, True, str(exc)[:70])
        return
    except Exception as exc:  # noqa: BLE001
        check(label, False, f"抛的是 {type(exc).__name__}: {exc}")
        return
    check(label, False, "没有抛异常")


def main() -> int:
    with io.open(WF, encoding="utf-8") as handle:
        workflow = json.load(handle)

    spec = scan_workflow(workflow, fallback_tool_name="fallback_name")

    print("--- 工具元信息 ---")
    check("工具名来自 MCPWorkflowInput", spec.tool_name == "minimax_h3_ref2v", spec.tool_name)
    check("产物类型为 video", spec.output_kind == "video")
    check("已启用", spec.enabled)
    check("有工具描述", len(spec.description) > 50, f"{len(spec.description)} 字")
    check("无告警", not spec.warnings, str(spec.warnings))

    print("\n--- 端口表 ---")
    names = {port.name for port in spec.ports}
    check("端口数为 12", len(spec.ports) == 12, str(len(spec.ports)))
    check("8 个参考图端口齐全", {f"ref_image_{i}" for i in range(8)} <= names)
    check(
        "prompt / duration / fast_mode / seed 齐全",
        {"prompt", "duration", "fast_mode", "seed"} <= names,
    )
    check("文本端口排在最前", spec.ports[0].name == "prompt", spec.ports[0].name)

    by_name = {port.name: port for port in spec.ports}
    check("prompt 为必填", by_name["prompt"].required)
    check("ref_image_0 为必填", by_name["ref_image_0"].required)
    check("ref_image_5 为可选", not by_name["ref_image_5"].required)
    check(
        "duration 有范围 1-30",
        (by_name["duration"].minimum, by_name["duration"].maximum) == (1.0, 30.0),
    )
    check("seed 无范围限制", by_name["seed"].minimum is None)
    check("图片端口注入到 source", by_name["ref_image_0"].input_name == "source")
    check("文本端口注入到 value", by_name["prompt"].input_name == "value")
    check("端口节点 ID 与工作流一致", by_name["ref_image_0"].node_id == "137")

    print("\n--- seed 改线（widget 提升为插槽）---")
    base = spec.api_prompt
    seed_node_id = by_name["seed"].node_id
    check(
        "RandomNoise.noise_seed 引用了 seed 节点",
        base["129"]["inputs"].get("noise_seed") == [seed_node_id, 0],
        json.dumps(base["129"]["inputs"].get("noise_seed")),
    )

    print("\n--- JSON Schema ---")
    schema = spec.input_schema()
    props = schema["properties"]
    check("schema 有 12 个属性", len(props) == 12, str(len(props)))
    check("prompt 是 string", props["prompt"]["type"] == "string")
    check("duration 是 number", props["duration"]["type"] == "number")
    check("seed 是 integer", props["seed"]["type"] == "integer")
    check("fast_mode 是 boolean", props["fast_mode"]["type"] == "boolean")
    check(
        "required 恰好 3 个",
        sorted(schema["required"]) == ["prompt", "ref_image_0", "ref_image_1"],
        str(schema.get("required")),
    )
    check("图片端口描述里带来源说明", "data URI" in props["ref_image_0"]["description"])
    check(
        "可选图片端口说明「不传=摘掉支路」",
        "摘掉" in props["ref_image_5"]["description"],
    )
    check(
        "duration 带 minimum/maximum",
        props["duration"].get("minimum") == 1.0 and props["duration"].get("maximum") == 30.0,
    )

    print("\n--- 参数注入 ---")
    prompt, notes = apply_inputs(
        spec,
        values={
            "prompt": "测试提示词：<ref_image_0> 是主角。",
            "ref_image_0": "https://example.com/a.png",
            "ref_image_1": "data:image/png;base64,AAAA",
            "duration": 8.5,
            "seed": 42,
            "fast_mode": True,
        },
    )
    check("prompt 注入成功", prompt[N_TEXT]["inputs"]["value"].startswith("测试提示词"))
    check(
        "ref_image_0 注入到 source",
        prompt["137"]["inputs"]["source"] == "https://example.com/a.png",
    )
    check("ref_image_1 注入 data URI", prompt["139"]["inputs"]["source"].startswith("data:image/png"))
    check("duration 注入为 float", prompt["132"]["inputs"]["value"] == 8.5)
    check("seed 注入为 int", prompt[seed_node_id]["inputs"]["value"] == 42)
    check("fast_mode 注入为 bool", prompt["146"]["inputs"]["value"] is True)
    check(
        "原始 spec 未被污染（深拷贝生效）",
        spec.api_prompt[N_TEXT]["inputs"]["value"] != prompt[N_TEXT]["inputs"]["value"],
    )

    print("\n--- 可选参考图：不传 = 摘掉支路（核心语义）---")
    check("可选端口节点已从 prompt 摘除", all(n not in prompt for n in N_IMG_OPTIONAL), str([n for n in N_IMG_OPTIONAL if n in prompt]))
    h3_inputs = prompt[N_H3]["inputs"]
    check(
        "H3 只剩 2 条 ref_images 连线",
        sorted(k for k in h3_inputs if k.startswith("ref_images."))
        == ["ref_images.ref_image_0", "ref_images.ref_image_1"],
        str(sorted(k for k in h3_inputs if k.startswith("ref_images."))),
    )
    check("必填图片支路仍在", h3_inputs.get("ref_images.ref_image_0") == ["137", 0])
    check("notes 说明了摘除动作", any("摘掉" in n and "ref_image_2" in n for n in notes), str(notes[:2]))
    check("摘除条数正确（6 张可选图）", sum("摘掉" in n for n in notes) == 6, str(sum("摘掉" in n for n in notes)))

    print("\n--- 可选参考图：传了就保留 ---")
    prompt_full, notes_full = apply_inputs(
        spec,
        values={
            "prompt": "x",
            "ref_image_0": "a.png",
            "ref_image_1": "b.png",
            **{f"ref_image_{i}": f"r{i}.png" for i in range(2, 8)},
        },
    )
    check("8 条 ref_images 连线齐全", len([k for k in prompt_full[N_H3]["inputs"] if k.startswith("ref_images.")]) == 8)
    check("ref_image_5 注入成功", prompt_full["150"]["inputs"]["source"] == "r5.png")
    check("全部传满时没有摘除 notes", not any("摘掉" in n for n in notes_full), str(notes_full))

    print("\n--- prune_optional=False 保留旧行为 ---")
    prompt_keep, _ = apply_inputs(
        spec,
        values={"prompt": "x", "ref_image_0": "a.png", "ref_image_1": "b.png"},
        prune_optional=False,
    )
    check("端口节点仍保留", all(n in prompt_keep for n in N_IMG_OPTIONAL))
    check("H3 仍有 8 条连线", len([k for k in prompt_keep[N_H3]["inputs"] if k.startswith("ref_images.")]) == 8)

    print("\n--- 类型强转与范围夹取 ---")
    prompt2, _ = apply_inputs(
        spec,
        values={
            "prompt": "x",
            "ref_image_0": "a.png",
            "ref_image_1": "b.png",
            "duration": "99",  # 字符串 + 超上限
            "seed": "123.7",  # 字符串小数
            "fast_mode": "yes",  # 字符串真值
        },
    )
    check("duration 被夹到上限 30", prompt2["132"]["inputs"]["value"] == 30.0, str(prompt2["132"]["inputs"]["value"]))
    check("seed 字符串小数转整数 124", prompt2[seed_node_id]["inputs"]["value"] == 124)
    check("fast_mode 'yes' -> True", prompt2["146"]["inputs"]["value"] is True)

    print("\n--- 图片端口多值 = 批处理 ---")
    prompt3, _ = apply_inputs(
        spec,
        values={"prompt": "x", "ref_image_0": ["a.png", "b.png"], "ref_image_1": "c.png"},
    )
    check("列表拼成多行", prompt3["137"]["inputs"]["source"] == "a.png\nb.png")

    print("\n--- override 逃生通道 ---")
    prompt4, notes4 = apply_inputs(
        spec,
        values={"prompt": "x", "ref_image_0": "a.png", "ref_image_1": "b.png"},
        overrides={
            "115.megapixels": 1.0,  # 按节点 ID
            "Int (Full).value": 28,  # 按节点标题
            "136.ref_images.ref_image_8": ["137", 0],  # 输入名自带点号
            "92.filename_prefix": "video/mcp_test",
        },
    )
    check("按节点 ID override", prompt4[N_RES]["inputs"]["megapixels"] == 1.0)
    check("按标题 override", prompt4["143"]["inputs"]["value"] == 28)
    check(
        "带点号的动态输入名 override",
        prompt4[N_H3]["inputs"].get("ref_images.ref_image_8") == ["137", 0],
        json.dumps(prompt4[N_H3]["inputs"].get("ref_images.ref_image_8")),
    )
    check("override 与摘除互不干扰", "141" in prompt4 and prompt4[N_SWITCH]["inputs"]["switch"] == ["146", 0])
    check(
        "override 不产生额外 notes（只记摘除）",
        all("摘掉" in n for n in notes4),
        str(notes4),
    )

    print("\n--- 错误处理 ---")
    expect_raises(
        "未知端口名报错",
        PortError,
        lambda: apply_inputs(
            spec,
            values={"prompt": "x", "ref_image_0": "a", "ref_image_1": "b", "nonexistent": 1},
        ),
    )
    expect_raises("缺必填端口报错", PortError, lambda: apply_inputs(spec, values={"duration": 5}))
    expect_raises(
        "override 打不中目标报错",
        PortError,
        lambda: apply_inputs(
            spec,
            values={"prompt": "x", "ref_image_0": "a", "ref_image_1": "b"},
            overrides={"9999.foo": 1},
        ),
    )

    _, notes5 = apply_inputs(spec, values={"bogus": 1}, strict=False)
    check("strict=False 只记 notes 不抛异常", len(notes5) >= 2, str(notes5))
    check(
        "strict=False 的 notes 同时含未知端口与缺必填",
        any("未知端口" in n for n in notes5) and any("缺少必填端口" in n for n in notes5),
        str(notes5),
    )

    print("\n--- 必填端口不沿用节点旧值 ---")
    expect_raises(
        "必填端口传空串仍报错",
        PortError,
        lambda: apply_inputs(spec, values={"prompt": "   ", "ref_image_0": "a", "ref_image_1": "b"}),
    )
    expect_raises(
        "必填端口显式传 None 仍报错",
        PortError,
        lambda: apply_inputs(spec, values={"prompt": None, "ref_image_0": "a", "ref_image_1": "b"}),
    )
    expect_raises(
        "必填图片端口传空列表仍报错",
        PortError,
        lambda: apply_inputs(spec, values={"prompt": "x", "ref_image_0": [], "ref_image_1": "b"}),
    )
    ok = False
    try:
        apply_inputs(spec, values={"prompt": "x", "ref_image_0": "a", "ref_image_1": "b"})
        ok = True
    except PortError as exc:  # noqa: BLE001
        ok = f"意外报错: {exc}"
    check("必填齐全时不报错", ok is True, "" if ok is True else str(ok))

    print("\n--- 空值语义 ---")
    prompt6, _ = apply_inputs(
        spec,
        values={
            "prompt": "x",
            "ref_image_0": "a.png",
            "ref_image_1": "b.png",
            "fast_mode": False,  # False 是有效值，不是"没给"
            "seed": 0,  # 0 同理
        },
    )
    check("非必填端口传 False 正常注入", prompt6[N_BOOL]["inputs"]["value"] is False)
    check("非必填端口传 0 正常注入", prompt6[seed_node_id]["inputs"]["value"] == 0)

    prompt7, notes7 = apply_inputs(
        spec,
        values={"prompt": "x", "ref_image_0": "a.png", "ref_image_1": "b.png", "ref_image_5": ""},
    )
    check("可选图片传空串同样按「没给」处理，支路被摘掉", "150" not in prompt7)
    check("摘除 notes 里有 ref_image_5", any("ref_image_5" in n for n in notes7), str(notes7))

    prompt8, _ = apply_inputs(
        spec,
        values={"prompt": "x", "ref_image_0": "a.png", "ref_image_1": "b.png", "duration": None},
    )
    check(
        "传 None 的非必填端口保留原默认值",
        prompt8["132"]["inputs"]["value"] == 10.0,
        str(prompt8["132"]["inputs"]["value"]),
    )

    print("\n--- 重复端口名检测 ---")
    dup = json.loads(json.dumps(workflow))
    for node in dup["nodes"]:
        if node.get("type") == "MCPImageInput" and node["id"] == 139:
            node["widgets_values_named"]["name"] = "ref_image_0"
            node["widgets_values"][0] = "ref_image_0"
    expect_raises("端口名重复报错", PortError, lambda: scan_workflow(dup))

    print()
    if FAILED:
        print(f"❌ {len(FAILED)} 项失败: {FAILED}")
        return 1
    print("✅ 全部通过")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
