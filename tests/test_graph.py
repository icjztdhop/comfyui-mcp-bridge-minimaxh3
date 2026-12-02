"""动态编排的纯逻辑测试：节点索引、图校验、诊断包。

全部离线，不需要 ComfyUI / GPU / mcp 包。

运行：
    python tests/test_graph.py
"""

from __future__ import annotations

import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, ".."))

import mcp_graph as G  # noqa: E402

PASSED = 0
FAILED = 0
FAILED_NAMES = []


def check(label, cond, detail=""):
    global PASSED, FAILED
    if cond:
        PASSED += 1
        print(f"  [PASS] {label}")
    else:
        FAILED += 1
        FAILED_NAMES.append(label)
        print(f"  [FAIL] {label}  {detail}")


# 一个缩小的 object_info，够覆盖所有编排场景
FAKE_INFO = {
    "CheckpointLoaderSimple": {
        "input": {"required": {"ckpt_name": [["a.safetensors", "b.safetensors"], {}]}},
        "output": ["MODEL", "CLIP", "VAE"],
        "output_name": ["MODEL", "CLIP", "VAE"],
        "output_node": False,
        "category": "loaders",
        "description": "Load a checkpoint",
    },
    "CLIPTextEncode": {
        "input": {
            "required": {
                "text": ["STRING", {"default": "", "multiline": True}],
                "clip": ["CLIP"],
            }
        },
        "output": ["CONDITIONING"],
        "output_node": False,
        "category": "conditioning",
    },
    "EmptyLatentImage": {
        "input": {
            "required": {
                "width": ["INT", {"default": 512, "min": 64, "max": 8192}],
                "height": ["INT", {"default": 512}],
                "batch_size": ["INT", {"default": 1}],
            }
        },
        "output": ["LATENT"],
        "output_node": False,
        "category": "latent",
    },
    "KSampler": {
        "input": {
            "required": {
                "model": ["MODEL"],
                "positive": ["CONDITIONING"],
                "negative": ["CONDITIONING"],
                "latent_image": ["LATENT"],
                "seed": ["INT", {"default": 0}],
                "steps": ["INT", {"default": 20}],
                "cfg": ["FLOAT", {"default": 8.0}],
                "sampler_name": [["euler", "dpmpp_2m"], {}],
                "scheduler": [["normal", "karras"], {}],
                "denoise": ["FLOAT", {"default": 1.0}],
            }
        },
        "output": ["LATENT"],
        "output_node": False,
        "category": "sampling",
    },
    "VAEDecode": {
        "input": {"required": {"samples": ["LATENT"], "vae": ["VAE"]}},
        "output": ["IMAGE"],
        "output_node": False,
        "category": "latent",
    },
    "SaveImage": {
        "input": {
            "required": {
                "images": ["IMAGE"],
                "filename_prefix": ["STRING", {"default": "ComfyUI"}],
            }
        },
        "output": [],
        "output_node": True,
        "category": "image",
    },
    "MCPProbe": {
        "input": {
            "required": {"label": ["STRING", {"default": "probe"}], "value": ["*", {}]},
            "optional": {"max_images": ["INT", {"default": 4}]},
        },
        "output": ["*"],
        "output_node": True,
        "category": "MCP",
    },
    "OldNode": {
        "input": {"required": {"x": ["INT", {"default": 0}]}},
        "output": ["INT"],
        "output_node": False,
        "category": "legacy",
        "deprecated": True,
    },
    "AltSampler": {
        "input": {"required": {"model": ["MODEL"], "latent_image": ["LATENT"]}},
        "output": ["LATENT"],
        "output_node": False,
        "category": "sampling",
    },
    # ComfyUI 0.3x 的 V3 动态节点：真实工作流里到处都是，静态检查必须放过
    "SwitchNode": {
        "input": {
            "required": {
                "switch": ["BOOLEAN", {}],
                "on_false": ["COMFY_MATCHTYPE_V3", {"lazy": True}],
                "on_true": ["COMFY_MATCHTYPE_V3", {"lazy": True}],
            }
        },
        "output": ["COMFY_MATCHTYPE_V3"],
        "output_node": False,
        "category": "logic",
    },
    "MathExpression": {
        "input": {
            "required": {
                "expression": ["STRING", {"default": "a + b", "multiline": True}],
                "values": ["COMFY_AUTOGROW_V3", {"template": {"names": ["a", "b"]}}],
            }
        },
        "output": ["FLOAT", "INT", "BOOLEAN"],
        "output_node": False,
        "category": "logic",
    },
    "SaveVideo": {
        "input": {
            "required": {
                "video": ["VIDEO"],
                "filename_prefix": ["STRING", {"default": "video/x"}],
                "format": [
                    "COMFY_DYNAMICCOMBO_V3",
                    {"options": [{"key": "auto", "inputs": {}}, {"key": "mp4", "inputs": {}}]},
                ],
            }
        },
        "output": [],
        "output_node": True,
        "category": "video",
    },
}


def good_graph():
    """一张最小的、完全合法的图。"""
    return {
        "1": {"class_type": "CheckpointLoaderSimple", "inputs": {"ckpt_name": "a.safetensors"}},
        "2": {"class_type": "CLIPTextEncode", "inputs": {"text": "a cat", "clip": ["1", 1]}},
        "3": {"class_type": "CLIPTextEncode", "inputs": {"text": "ugly", "clip": ["1", 1]}},
        "4": {"class_type": "EmptyLatentImage", "inputs": {"width": 512, "height": 512, "batch_size": 1}},
        "5": {
            "class_type": "KSampler",
            "inputs": {
                "model": ["1", 0],
                "positive": ["2", 0],
                "negative": ["3", 0],
                "latent_image": ["4", 0],
                "seed": 7,
                "steps": 20,
                "cfg": 8.0,
                "sampler_name": "euler",
                "scheduler": "normal",
                "denoise": 1.0,
            },
        },
        "6": {"class_type": "VAEDecode", "inputs": {"samples": ["5", 0], "vae": ["1", 2]}},
        "7": {"class_type": "SaveImage", "inputs": {"images": ["6", 0], "filename_prefix": "ok"}},
    }


def test_type_helpers():
    print("\n[1] 类型工具")
    check("spec_type 拆出 INT 默认值", G.spec_type(["INT", {"default": 5}]) == ("INT", {"default": 5}))
    check("spec_type 把枚举识别成 COMBO", G.spec_type([["a", "b"], {}])[0] == "COMBO")
    check("spec_type 容忍畸形输入", G.spec_type("nope") == ("?", {}))
    check("INT 可直接填值", G.is_widget_input(["INT", {}]) is True)
    check("MODEL 必须连线", G.is_widget_input(["MODEL", {}]) is False)
    check("forceInput 强制连线", G.is_widget_input(["STRING", {"forceInput": True}]) is False)
    check("['3',0] 是连线", G.is_link(["3", 0]) is True)
    check("[3,0] 数字 ID 也算连线", G.is_link([3, 0]) is True)
    check("字符串不是连线", G.is_link("euler") is False)
    check("三元组不是连线", G.is_link(["3", 0, 1]) is False)
    check("同类型兼容", G.types_compatible("IMAGE", "IMAGE") is True)
    check("通配符兼容", G.types_compatible("IMAGE", "*") is True and G.types_compatible("*", "LATENT") is True)
    check("不同类型不兼容", G.types_compatible("IMAGE", "LATENT") is False)


def test_index_catalog():
    print("\n[2] 节点目录（当字典查）")
    index = G.NodeIndex(FAKE_INFO)
    check("节点总数", len(index) == len(FAKE_INFO), len(index))

    by_name = index.catalog(query="ksampler")
    check("按名字搜到 KSampler", [n["class"] for n in by_name["nodes"]] == ["KSampler"], by_name["nodes"])

    by_out = index.catalog(produces="IMAGE")
    check("按输出类型查 IMAGE", [n["class"] for n in by_out["nodes"]] == ["VAEDecode"], by_out["nodes"])

    by_in = index.catalog(accepts="MODEL")
    check(
        "按输入类型查 MODEL",
        sorted(n["class"] for n in by_in["nodes"]) == ["AltSampler", "KSampler"],
        [n["class"] for n in by_in["nodes"]],
    )

    by_cat = index.catalog(category="sampling")
    check(
        "按分类查 sampling",
        sorted(n["class"] for n in by_cat["nodes"]) == ["AltSampler", "KSampler"],
        [n["class"] for n in by_cat["nodes"]],
    )

    check("默认隐藏 deprecated", "OldNode" not in [n["class"] for n in index.catalog(query="Old")["nodes"]])
    check(
        "显式要求才给 deprecated",
        "OldNode" in [n["class"] for n in index.catalog(query="Old", include_deprecated=True)["nodes"]],
    )

    page = index.catalog(limit=2, offset=0)
    check("分页 limit 生效", len(page["nodes"]) == 2, len(page["nodes"]))
    # OldNode 是 deprecated，默认不计入
    check("分页带总数", page["total"] == len(FAKE_INFO) - 1, page["total"])
    check(
        "要求 deprecated 时总数也跟着变",
        index.catalog(limit=2, include_deprecated=True)["total"] == len(FAKE_INFO),
        index.catalog(limit=2, include_deprecated=True)["total"],
    )

    card = index.catalog(query="KSampler")["nodes"][0]
    check("条目带输出类型", card["outputs"] == ["LATENT"], card)
    check("条目区分必须连线的输入", "model" in card["requires"], card)
    check("条目区分可直接填的参数", "seed" in card["widgets"], card)

    # 体积控制：50 个节点的目录不该超过 12KB
    big = {}
    for i in range(50):
        big[f"Node{i}"] = FAKE_INFO["KSampler"]
    size = len(str(G.NodeIndex(big).catalog(limit=50)))
    check("50 条目录体积可控（<12KB）", size < 12000, f"{size} 字符")


def test_index_schema():
    print("\n[3] 节点详情")
    index = G.NodeIndex(FAKE_INFO)
    schema = index.schema("KSampler")
    names = {item["name"]: item for item in schema["inputs"]}
    check("model 必须连线", names["model"]["link_only"] is True and names["model"]["required"] is True)
    check("seed 可直接填值", names["seed"]["link_only"] is False)
    check("seed 带默认值", names["seed"]["default"] == 0)
    check("sampler_name 是枚举", names["sampler_name"]["options"] == ["euler", "dpmpp_2m"])
    check("must_connect 只列必须连线的", sorted(schema["must_connect"]) == ["latent_image", "model", "negative", "positive"], schema["must_connect"])
    check("输出带索引", schema["outputs"][0] == {"index": 0, "type": "LATENT", "name": "LATENT", "is_list": False}, schema["outputs"])
    check("SaveImage 标成输出节点", index.schema("SaveImage")["is_output_node"] is True)

    try:
        index.schema("KSamplr")
        check("拼错名字应报错", False)
    except KeyError as exc:
        check("拼错名字给出相近候选", "KSampler" in str(exc), str(exc))


def test_validate_ok():
    print("\n[4] 合法图")
    index = G.NodeIndex(FAKE_INFO)
    result = G.validate_graph(good_graph(), index)
    check("校验通过", result["ok"] is True, result["errors"])
    check("没有 warning", result["warnings"] == [], result["warnings"])
    check("统计节点数", result["stats"]["nodes"] == 7, result["stats"])
    # node2.clip / node3.clip / node5×4 / node6×2 / node7.images = 9
    check("统计连线数", result["stats"]["links"] == 9, result["stats"])
    check("认出输出节点", result["stats"]["output_nodes"] == ["7"], result["stats"])


def test_validate_broken():
    print("\n[5] 各类坏图")
    index = G.NodeIndex(FAKE_INFO)

    graph = good_graph()
    graph["5"]["inputs"]["model"] = ["99", 0]
    errors = G.validate_graph(graph, index)["errors"]
    check("连到不存在的节点", any("不存在的节点 '99'" in e for e in errors), errors)

    graph = good_graph()
    graph["5"]["inputs"]["model"] = ["1", 9]
    errors = G.validate_graph(graph, index)["errors"]
    check("输出 slot 越界", any("第 9 个输出" in e for e in errors), errors)

    graph = good_graph()
    graph["6"]["inputs"]["vae"] = ["5", 0]  # KSampler 出的是 LATENT，VAEDecode 要 VAE
    errors = G.validate_graph(graph, index)["errors"]
    check("类型不匹配", any("需要 VAE" in e and "LATENT" in e for e in errors), errors)

    graph = good_graph()
    del graph["5"]["inputs"]["negative"]
    errors = G.validate_graph(graph, index)["errors"]
    check("必填输入缺失", any("negative" in e and "没连也没给值" in e for e in errors), errors)

    graph = good_graph()
    del graph["5"]["inputs"]["negative"]
    result = G.validate_graph(graph, index, intentional_empty=["5.negative"])
    check("声明留空后不再报错", result["ok"] is True, result["errors"])
    check("留空会出现在 infos", any("5.negative" in i for i in result["infos"]), result["infos"])
    check("留空记进 stats", result["stats"]["intentional_empty"] == ["5.negative"], result["stats"])

    # 声明了、但字段其实有值 —— 要提醒声明没生效，不能静默
    result = G.validate_graph(good_graph(), index, intentional_empty=["5.negative"])
    check("多余的留空声明给出 warning", any("5.negative" in w for w in result["warnings"]), result["warnings"])
    check("多余声明不影响通过", result["ok"] is True, result["errors"])

    result = G.validate_graph(good_graph(), index, intentional_empty=["99.foo"])
    check("留空声明指向不存在的节点也被指出", any("99.foo" in w for w in result["warnings"]), result["warnings"])

    graph = good_graph()
    del graph["4"]["inputs"]["width"]
    errors = G.validate_graph(graph, index)["errors"]
    check("widget 缺值给出默认值建议", any("默认值 512" in e for e in errors), errors)

    graph = good_graph()
    graph["9"] = {"class_type": "NoSuchNode", "inputs": {}}
    errors = G.validate_graph(graph, index)["errors"]
    check("未知节点类型", any("NoSuchNode" in e for e in errors), errors)

    graph = good_graph()
    graph["5"]["inputs"]["sampler_name"] = "euler_ancestral"
    errors = G.validate_graph(graph, index)["errors"]
    check("枚举值不合法", any("不在可选项里" in e for e in errors), errors)

    graph = good_graph()
    graph["7"]["inputs"]["images"] = ["7", 0]  # 自己连自己
    result = G.validate_graph(graph, index)
    check("自环被检出", any("环" in e for e in result["errors"]), result["errors"])

    graph = good_graph()
    graph["2"]["inputs"]["clip"] = ["3", 0]
    graph["3"]["inputs"]["clip"] = ["2", 0]
    result = G.validate_graph(graph, index)
    check("互相引用成环被检出", any("环" in e for e in result["errors"]), result["errors"])


def test_validate_v3_dynamic():
    print("\n[5.5] V3 动态节点（真实工作流里最常见的误报源）")
    index = G.NodeIndex(FAKE_INFO)

    # COMFY_MATCHTYPE_V3 两端都通吃
    check("动态类型接 MODEL", G.types_compatible("MODEL", "COMFY_MATCHTYPE_V3") is True)
    check("动态类型喂 INT", G.types_compatible("COMFY_MATCHTYPE_V3", "INT") is True)
    check("无关注释类型仍需检查", G.types_compatible("LATENT", "IMAGE") is False)

    graph = {
        "1": {"class_type": "EmptyLatentImage", "inputs": {"width": 64, "height": 64, "batch_size": 1}},
        "2": {"class_type": "SwitchNode", "inputs": {"switch": True, "on_false": ["1", 0], "on_true": ["1", 0]}},
        "3": {
            "class_type": "MathExpression",
            "inputs": {"expression": "a * 2", "values.a": ["2", 0]},
        },
        "4": {"class_type": "MCPProbe", "inputs": {"label": "p", "value": ["2", 0]}},
    }
    result = G.validate_graph(graph, index)
    check("switch 接不同类型不报错", result["ok"] is True, result["errors"])
    check("values.a 补齐了必填的 values", not any("5" in e for e in result["errors"]), result["errors"])
    check("不再警告 values.a 是未知输入", not any("values.a" in w for w in result["warnings"]), result["warnings"])

    # 动态组合的子字段：父字段存在就算认得
    graph = {
        "1": {"class_type": "SaveVideo", "inputs": {"video": "x", "filename_prefix": "a", "format.codec": "h264"}},
    }
    result = G.validate_graph(graph, index)
    check("format.codec 不报未知输入", not any("format.codec" in w for w in result["warnings"]), result["warnings"])
    check("format 的必填也不再报缺", not any("4.format" in e for e in result["errors"]), result["errors"])

    # 父字段压根不存在时，还是要提醒
    graph = {"1": {"class_type": "SaveVideo", "inputs": {"video": "x", "filename_prefix": "a", "nope.codec": "h264"}}}
    result = G.validate_graph(graph, index)
    check(
        "父字段不存在时提醒 nope.codec",
        any("nope.codec" in w for w in result["warnings"]),
        result["warnings"],
    )

    # 动态组合的 options 是结构体，不该原样倒给模型
    schema = index.schema("SaveVideo")
    fmt = {item["name"]: item for item in schema["inputs"]}["format"]
    check("动态组合标记成 options_dynamic", fmt.get("options_dynamic") is True, fmt)
    check("不把结构体塞进 options", "options" not in fmt, fmt)


def test_validate_unreachable():
    print("\n[6] 分支没接到输出")
    index = G.NodeIndex(FAKE_INFO)
    graph = good_graph()
    graph["8"] = {"class_type": "VAEDecode", "inputs": {"samples": ["5", 0], "vae": ["1", 2]}}
    result = G.validate_graph(graph, index)
    check("孤立分支给 warning 不是 error", result["ok"] is True, result["errors"])
    check("指出哪个节点不会被求值", any("['8']" in w for w in result["warnings"]), result["warnings"])

    graph = good_graph()
    del graph["7"]
    result = G.validate_graph(graph, index)
    check(
        "没有输出节点时给 warning",
        any("没有输出节点" in w for w in result["warnings"]),
        result["warnings"],
    )


def test_validate_shape():
    print("\n[7] 输入形状的容错")
    index = G.NodeIndex(FAKE_INFO)
    check("空图直接报错", G.validate_graph({}, index)["ok"] is False)
    check("非 dict 报错", G.validate_graph("nope", index)["ok"] is False)
    check(
        "接受 {prompt: ...} 包裹",
        G.validate_graph({"prompt": good_graph()}, index)["ok"] is True,
    )
    check(
        "数字节点 ID 归一成字符串",
        G.validate_graph({1: {"class_type": "SaveImage", "inputs": {"images": "x"}}}, index)["stats"]["nodes"] == 1,
    )
    # 错误太多时只回前 20 条
    many = {"1": {"class_type": "NoSuchNode", "inputs": {}}}
    for i in range(30):
        many[str(i + 10)] = {"class_type": f"Missing{i}", "inputs": {}}
    result = G.validate_graph(many, index)
    check("错误列表被截断到 20 条", len(result["errors"]) == 20, len(result["errors"]))
    check("但总数是真实的", result["errors_total"] == 31, result["errors_total"])


def test_diagnosis_helpers():
    print("\n[8] 诊断包辅助")
    raw = "\x1b[32mline one\x1b[0m\nline two\nline three\n"
    check("剥掉 ANSI 颜色", G.strip_ansi(raw) == "line one\nline two\nline three\n")
    before = {"bytes": len("line one\n"), "tail": "line one"}
    delta = G.log_delta(before, raw)
    check("按字节切出本次增量", delta.strip() == "line two\nline three", repr(delta))

    rotated = G.log_delta({"bytes": 9999, "tail": "line two"}, raw)
    check("日志被截断时按最后一行兜底", rotated.strip() == "line three", repr(rotated))
    check("没有提交前标记就给全量", G.log_delta(None, raw).startswith("line one"))

    stats = {
        "system": {
            "os": "linux",
            "ram_total": 64 * 1024**3,
            "comfyui_version": "0.33.0",
            "python_version": "3.10.14 (main, Jun 4 2026)",
            "pytorch_version": "2.13.0+cu130",
            "argv": ["main.py", "--port", "8188"],
        },
        "devices": [{"name": "NVIDIA L20", "vram_total": 46 * 1024**3, "vram_free": 20 * 1024**3}],
    }
    env = G.summarize_env(stats)
    check("拿到 ComfyUI 版本", env["comfyui_version"] == "0.33.0")
    check("python 去掉 build 信息", env["python"] == "3.10.14", env["python"])
    check("拿到 GPU 名字", env["gpu"][0]["name"] == "NVIDIA L20", env["gpu"])
    check("显存换算成 GB", env["gpu"][0]["vram_total_gb"] == 46.0, env["gpu"])
    check("空输入不炸", G.summarize_env(None) == {})

    status = {
        "status_str": "error",
        "messages": [
            ["execution_start", {"prompt_id": "x"}],
            [
                "execution_error",
                {
                    "node_id": "5",
                    "node_type": "KSampler",
                    "exception_type": "torch.OutOfMemoryError",
                    "exception_message": "CUDA out of memory",
                    "traceback": ["a", "b"],
                },
            ],
        ],
    }
    err = G.extract_error(status)
    check("挖出异常类型", err["exception_type"] == "torch.OutOfMemoryError", err)
    check("带上出错节点", err["node_id"] == "5" and err["node_type"] == "KSampler", err)
    check("成功状态没有错误", G.extract_error({"status_str": "success", "messages": []}) is None)


def main():
    for fn in (
        test_type_helpers,
        test_index_catalog,
        test_index_schema,
        test_validate_ok,
        test_validate_broken,
        test_validate_v3_dynamic,
        test_validate_unreachable,
        test_validate_shape,
        test_diagnosis_helpers,
    ):
        fn()
    print(f"\n{'-' * 46}\n{PASSED} 通过, {FAILED} 失败")
    if FAILED:
        print("❌ 失败项:", FAILED_NAMES)
        return 1
    print("✅ 全部通过")
    return 0


if __name__ == "__main__":
    sys.exit(main())
