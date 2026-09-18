"""MCP 桥接节点。

设计要点：**每个节点就是一个"命名端口"**。节点上的 ``name`` widget 决定了这个端口在
MCP 工具 schema 里叫什么；MCP 侧调用时按名字把值注入进去。

为什么用"注入 widget 值"而不是"节点运行时去共享内存里取值"？
因为注入是**随任务走**的——每个排队的 prompt 自带自己的参数副本，天然并发安全，
也不会出现两个任务抢同一份全局状态的竞态。同时 ComfyUI 的缓存机制能正确识别
参数变化（值变了 -> 输入哈希变了 -> 重新执行）。

节点清单
--------
* ``MCPImageInput``    网络传入图片（IMAGE + MASK）
* ``MCPTextInput``     网络传入提示词 / 任意文本
* ``MCPWorkflowInput`` 工作流入口声明：把这张工作流注册成一个 MCP 工具
* ``MCPIntInput``      网络传入整数（seed / steps / length …）
* ``MCPFloatInput``    网络传入浮点数（cfg / denoise / 时长 …）
* ``MCPBooleanInput``  网络传入开关
"""

from __future__ import annotations

import json
import logging

from . import media

logger = logging.getLogger("comfyui_mcp_bridge")

CATEGORY = "MCP"

_NAME_TOOLTIP = "MCP 端口名。MCP 调用时用这个名字给该端口赋值，同一张工作流内必须唯一。"
_INJECTED_TOOLTIP = "由 MCP 注入，手动填写时作为默认值。"


class MCPImageInput:
    """网络传入图片。

    ``source`` 支持 data URI / http(s) URL / 本地路径 / input 目录文件名 / 裸 base64；
    多行则拼成 batch。``fallback`` 是在 ComfyUI 界面里单独调试时用的兜底图。
    """

    @classmethod
    def INPUT_TYPES(cls):
        return {
            "required": {
                "name": (
                    "STRING",
                    {"default": "image", "tooltip": _NAME_TOOLTIP},
                ),
            },
            "optional": {
                "source": (
                    "STRING",
                    {
                        "default": "",
                        "multiline": True,
                        "dynamicPrompts": False,
                        "tooltip": "图片来源，" + _INJECTED_TOOLTIP + " 多行=批处理。",
                    },
                ),
                "fallback": (
                    "STRING",
                    {
                        "default": "",
                        "tooltip": (
                            "source 为空时的兜底图（界面单独调试用）。"
                            "填 input 目录下的文件名，或绝对路径。"
                            "MCP 注入的 source 优先级更高。"
                        ),
                    },
                ),
                "required_port": (
                    "BOOLEAN",
                    {
                        "default": True,
                        "label_on": "必填",
                        "label_off": "可选",
                        "tooltip": "写进 MCP 工具 schema 的 required 里。",
                    },
                ),
                "description": (
                    "STRING",
                    {
                        "default": "",
                        "multiline": True,
                        "dynamicPrompts": False,
                        "tooltip": "端口说明，会作为参数描述暴露给 AI。写清楚它有助于模型正确传参。",
                    },
                ),
            },
        }

    RETURN_TYPES = ("IMAGE", "MASK")
    RETURN_NAMES = ("image", "mask")
    FUNCTION = "load"
    CATEGORY = CATEGORY
    DESCRIPTION = "MCP 图片入口：接收网络传入的图片（data URI / URL / 路径 / base64）。"

    def load(
        self,
        name,
        source="",
        fallback="",
        required_port=True,
        description="",
    ):
        try:
            return media.load_images(source, fallback)
        except media.MediaError as exc:
            raise RuntimeError(f"[MCP 端口 '{name}'] {exc}") from exc

    @classmethod
    def IS_CHANGED(cls, name, source="", fallback="", **_kwargs):
        return media.source_fingerprint(source, fallback)


class MCPTextInput:
    """网络传入提示词 / 任意文本。"""

    @classmethod
    def INPUT_TYPES(cls):
        return {
            "required": {
                "name": (
                    "STRING",
                    {"default": "prompt", "tooltip": _NAME_TOOLTIP},
                ),
                "value": (
                    "STRING",
                    {
                        "default": "",
                        "multiline": True,
                        "dynamicPrompts": False,
                        "tooltip": "文本内容，" + _INJECTED_TOOLTIP,
                    },
                ),
            },
            "optional": {
                "required_port": (
                    "BOOLEAN",
                    {"default": True, "label_on": "必填", "label_off": "可选"},
                ),
                "description": (
                    "STRING",
                    {
                        "default": "",
                        "multiline": True,
                        "dynamicPrompts": False,
                        "tooltip": "端口说明，作为参数描述暴露给 AI。",
                    },
                ),
            },
        }

    RETURN_TYPES = ("STRING",)
    RETURN_NAMES = ("text",)
    FUNCTION = "emit"
    CATEGORY = CATEGORY
    DESCRIPTION = "MCP 文本入口：接收网络传入的提示词或任意字符串。"

    def emit(self, name, value="", required_port=True, description=""):
        return (value,)


class MCPIntInput:
    """网络传入整数（seed / steps / length…）。"""

    @classmethod
    def INPUT_TYPES(cls):
        return {
            "required": {
                "name": ("STRING", {"default": "seed", "tooltip": _NAME_TOOLTIP}),
                "value": (
                    "INT",
                    {
                        "default": 0,
                        "min": -0x7FFFFFFFFFFFFFFF,
                        "max": 0x7FFFFFFFFFFFFFFF,
                        "control_after_generate": True,
                        "tooltip": _INJECTED_TOOLTIP,
                    },
                ),
            },
            "optional": {
                "minimum": ("INT", {"default": 0, "min": -0x7FFFFFFFFFFFFFFF, "max": 0x7FFFFFFFFFFFFFFF}),
                "maximum": ("INT", {"default": 0, "min": -0x7FFFFFFFFFFFFFFF, "max": 0x7FFFFFFFFFFFFFFF}),
                "required_port": (
                    "BOOLEAN",
                    {"default": False, "label_on": "必填", "label_off": "可选"},
                ),
                "description": ("STRING", {"default": "", "multiline": True, "dynamicPrompts": False}),
            },
        }

    RETURN_TYPES = ("INT",)
    RETURN_NAMES = ("value",)
    FUNCTION = "emit"
    CATEGORY = CATEGORY
    DESCRIPTION = "MCP 整数入口。minimum/maximum 都为 0 时表示不限制，会写进工具 schema。"

    def emit(
        self,
        name,
        value=0,
        minimum=0,
        maximum=0,
        required_port=False,
        description="",
    ):
        if minimum != maximum:
            value = max(minimum, min(maximum, value))
        return (int(value),)


class MCPFloatInput:
    """网络传入浮点数（cfg / denoise / 时长…）。"""

    @classmethod
    def INPUT_TYPES(cls):
        return {
            "required": {
                "name": ("STRING", {"default": "strength", "tooltip": _NAME_TOOLTIP}),
                "value": (
                    "FLOAT",
                    {
                        "default": 1.0,
                        "min": -1e9,
                        "max": 1e9,
                        "step": 0.01,
                        "tooltip": _INJECTED_TOOLTIP,
                    },
                ),
            },
            "optional": {
                "minimum": ("FLOAT", {"default": 0.0, "min": -1e9, "max": 1e9, "step": 0.01}),
                "maximum": ("FLOAT", {"default": 0.0, "min": -1e9, "max": 1e9, "step": 0.01}),
                "required_port": (
                    "BOOLEAN",
                    {"default": False, "label_on": "必填", "label_off": "可选"},
                ),
                "description": ("STRING", {"default": "", "multiline": True, "dynamicPrompts": False}),
            },
        }

    RETURN_TYPES = ("FLOAT",)
    RETURN_NAMES = ("value",)
    FUNCTION = "emit"
    CATEGORY = CATEGORY
    DESCRIPTION = "MCP 浮点数入口。minimum/maximum 都为 0 时表示不限制。"

    def emit(
        self,
        name,
        value=1.0,
        minimum=0.0,
        maximum=0.0,
        required_port=False,
        description="",
    ):
        if minimum != maximum:
            value = max(minimum, min(maximum, value))
        return (float(value),)


class MCPBooleanInput:
    """网络传入开关。"""

    @classmethod
    def INPUT_TYPES(cls):
        return {
            "required": {
                "name": ("STRING", {"default": "enabled", "tooltip": _NAME_TOOLTIP}),
                "value": ("BOOLEAN", {"default": False, "tooltip": _INJECTED_TOOLTIP}),
            },
            "optional": {
                "required_port": (
                    "BOOLEAN",
                    {"default": False, "label_on": "必填", "label_off": "可选"},
                ),
                "description": ("STRING", {"default": "", "multiline": True, "dynamicPrompts": False}),
            },
        }

    RETURN_TYPES = ("BOOLEAN",)
    RETURN_NAMES = ("value",)
    FUNCTION = "emit"
    CATEGORY = CATEGORY
    DESCRIPTION = "MCP 布尔入口。"

    def emit(self, name, value=False, required_port=False, description=""):
        return (bool(value),)


class MCPWorkflowInput:
    """工作流入口声明：把这张工作流注册成一个可被 AI 调用的 MCP 工具。

    这是"传入工作流"的落点。工作流本身是数据而不是张量，所以它不通过连线流动，
    而是由本节点声明元信息 —— MCP 服务器扫描工作流 JSON，看到这个节点就知道：

    1. 这张图应该暴露成一个名叫 ``tool_name`` 的 MCP 工具；
    2. ``description`` 是给模型看的工具说明；
    3. 图里所有 ``MCP*Input`` 节点构成这个工具的参数表；
    4. ``output_kind`` 告诉 MCP 侧该去收集什么类型的产物。

    AI 也可以反过来把一整张新工作流 POST 到 ``/mcp/workflows`` 动态注册，
    只要那张图里同样带着本节点。
    """

    @classmethod
    def INPUT_TYPES(cls):
        return {
            "required": {
                "tool_name": (
                    "STRING",
                    {
                        "default": "my_workflow",
                        "tooltip": "MCP 工具名，建议用 snake_case，需在服务器内唯一。",
                    },
                ),
                "description": (
                    "STRING",
                    {
                        "default": "",
                        "multiline": True,
                        "dynamicPrompts": False,
                        "tooltip": "工具说明。这是模型判断「什么时候该用这张工作流」的唯一依据，写详细些。",
                    },
                ),
            },
            "optional": {
                "output_kind": (
                    ["auto", "image", "video", "audio", "text", "none"],
                    {"default": "auto", "tooltip": "期望产物类型，auto 表示自动探测。"},
                ),
                "enabled": (
                    "BOOLEAN",
                    {
                        "default": True,
                        "label_on": "已暴露",
                        "label_off": "已禁用",
                        "tooltip": "关掉后 MCP 服务器不再暴露这张工作流。",
                    },
                ),
            },
        }

    RETURN_TYPES = ("STRING",)
    RETURN_NAMES = ("tool_name",)
    FUNCTION = "declare"
    CATEGORY = CATEGORY
    OUTPUT_NODE = True
    DESCRIPTION = "MCP 工作流入口：把当前工作流声明成一个 AI 可调用的 MCP 工具。"

    def declare(
        self,
        tool_name,
        description="",
        output_kind="auto",
        enabled=True,
    ):
        manifest = {
            "tool_name": tool_name,
            "description": description,
            "output_kind": output_kind,
            "enabled": bool(enabled),
        }
        logger.info("[MCP] 工作流入口: %s", json.dumps(manifest, ensure_ascii=False))
        return {
            "ui": {"text": [json.dumps(manifest, ensure_ascii=False, indent=2)]},
            "result": (tool_name,),
        }


NODE_CLASS_MAPPINGS = {
    "MCPImageInput": MCPImageInput,
    "MCPTextInput": MCPTextInput,
    "MCPWorkflowInput": MCPWorkflowInput,
    "MCPIntInput": MCPIntInput,
    "MCPFloatInput": MCPFloatInput,
    "MCPBooleanInput": MCPBooleanInput,
}

NODE_DISPLAY_NAME_MAPPINGS = {
    "MCPImageInput": "MCP 图片入口 (Image In)",
    "MCPTextInput": "MCP 文本入口 (Text In)",
    "MCPWorkflowInput": "MCP 工作流入口 (Workflow)",
    "MCPIntInput": "MCP 整数入口 (Int In)",
    "MCPFloatInput": "MCP 浮点入口 (Float In)",
    "MCPBooleanInput": "MCP 开关入口 (Bool In)",
}
