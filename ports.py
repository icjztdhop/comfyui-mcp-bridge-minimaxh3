"""端口扫描与参数注入。

把一张工作流"编译"成 MCP 工具的两步：

1. :func:`scan_workflow` —— 扫出工作流里所有 ``MCP*Input`` 节点，得到端口表和
   ``MCPWorkflowInput`` 声明的工具元信息，进而生成 JSON Schema 给 AI 看。
2. :func:`apply_inputs` —— 把 AI 传来的参数注入到 API prompt 对应节点的 widget 上。

注入是纯函数式的：改的是这次要排队的 prompt 副本，不动任何全局状态，所以并发安全。
"""

from __future__ import annotations

import copy
import re
from typing import Any, Dict, List, Optional, Tuple

from .graph_convert import is_api_format, to_api_prompt, unwrap_workflow

# 端口节点类型 -> (被注入的输入名, 端口种类)
PORT_NODES: Dict[str, Tuple[str, str]] = {
    "MCPImageInput": ("source", "image"),
    "MCPTextInput": ("value", "text"),
    "MCPIntInput": ("value", "int"),
    "MCPFloatInput": ("value", "float"),
    "MCPBooleanInput": ("value", "boolean"),
}

MANIFEST_NODE = "MCPWorkflowInput"

_JSON_TYPES = {
    "image": "string",
    "text": "string",
    "int": "integer",
    "float": "number",
    "boolean": "boolean",
}

_IMAGE_HINT = (
    "图片来源，可以是：https(s) URL、data URI（data:image/png;base64,...）、"
    "运行 ComfyUI 那台机器上的绝对路径，或 ComfyUI input 目录下的文件名。"
    "多行表示批量输入。"
)


class PortError(Exception):
    """端口定义或参数注入有问题。"""


class Port:
    """一个命名端口。"""

    __slots__ = (
        "name",
        "kind",
        "node_id",
        "input_name",
        "default",
        "required",
        "description",
        "minimum",
        "maximum",
        "title",
    )

    def __init__(
        self,
        name: str,
        kind: str,
        node_id: str,
        input_name: str,
        default: Any = None,
        required: bool = False,
        description: str = "",
        minimum: Any = None,
        maximum: Any = None,
        title: str = "",
    ) -> None:
        self.name = name
        self.kind = kind
        self.node_id = node_id
        self.input_name = input_name
        self.default = default
        self.required = required
        self.description = description
        self.minimum = minimum
        self.maximum = maximum
        self.title = title

    def to_dict(self) -> Dict[str, Any]:
        data = {
            "name": self.name,
            "kind": self.kind,
            "node_id": self.node_id,
            "input": self.input_name,
            "required": self.required,
            "default": self.default,
            "description": self.description,
        }
        if self.minimum is not None:
            data["minimum"] = self.minimum
        if self.maximum is not None:
            data["maximum"] = self.maximum
        if self.title:
            data["title"] = self.title
        return data


class WorkflowSpec:
    """一张工作流对应的 MCP 工具规格。"""

    def __init__(
        self,
        api_prompt: Dict[str, Any],
        ports: List[Port],
        tool_name: str,
        description: str,
        output_kind: str = "auto",
        enabled: bool = True,
        warnings: Optional[List[str]] = None,
        source_format: str = "ui",
    ) -> None:
        self.api_prompt = api_prompt
        self.ports = ports
        self.tool_name = tool_name
        self.description = description
        self.output_kind = output_kind
        self.enabled = enabled
        self.warnings = warnings or []
        self.source_format = source_format

    # ---------------------------------------------------------------- schema

    def input_schema(self) -> Dict[str, Any]:
        """生成 JSON Schema（MCP 工具的 inputSchema）。"""
        properties: Dict[str, Any] = {}
        required: List[str] = []

        for port in self.ports:
            prop: Dict[str, Any] = {"type": _JSON_TYPES.get(port.kind, "string")}
            desc_parts = []
            if port.description:
                desc_parts.append(port.description)
            if port.kind == "image":
                desc_parts.append(_IMAGE_HINT)
                if not port.required:
                    desc_parts.append(
                        "可选：不传就把这条参考支路从图里摘掉（等同于没有这张参考图）。"
                    )
            if port.default not in (None, ""):
                desc_parts.append(f"默认值: {port.default!r}")
            if desc_parts:
                prop["description"] = " ".join(desc_parts)
            if port.kind == "image":
                prop["format"] = "uri-reference"
            if port.minimum is not None:
                prop["minimum"] = port.minimum
            if port.maximum is not None:
                prop["maximum"] = port.maximum
            if port.default is not None and port.kind != "image":
                prop["default"] = port.default

            properties[port.name] = prop
            if port.required:
                required.append(port.name)

        schema: Dict[str, Any] = {
            "type": "object",
            "properties": properties,
            "additionalProperties": False,
        }
        if required:
            schema["required"] = required
        return schema

    def to_dict(self, include_prompt: bool = False) -> Dict[str, Any]:
        data = {
            "tool_name": self.tool_name,
            "description": self.description,
            "output_kind": self.output_kind,
            "enabled": self.enabled,
            "source_format": self.source_format,
            "node_count": len(self.api_prompt),
            "ports": [p.to_dict() for p in self.ports],
            "input_schema": self.input_schema(),
        }
        if self.warnings:
            data["warnings"] = self.warnings
        if include_prompt:
            data["api_prompt"] = self.api_prompt
        return data

    def port(self, name: str) -> Optional[Port]:
        for candidate in self.ports:
            if candidate.name == name:
                return candidate
        return None


# ------------------------------------------------------------------- scanning


def _as_number(value: Any) -> Optional[float]:
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return value
    return None


def scan_workflow(
    workflow: Dict[str, Any],
    object_info: Optional[Dict[str, Any]] = None,
    fallback_tool_name: str = "workflow",
) -> WorkflowSpec:
    """把工作流（UI 或 API 格式）扫描成 :class:`WorkflowSpec`。"""
    raw = unwrap_workflow(workflow)
    source_format = "api" if is_api_format(raw) else "ui"
    api_prompt, warnings = to_api_prompt(raw, object_info=object_info)

    ports: List[Port] = []
    seen: Dict[str, str] = {}
    tool_name = fallback_tool_name
    description = ""
    output_kind = "auto"
    enabled = True
    manifest_found = False

    for node_id, node in api_prompt.items():
        class_type = node.get("class_type")
        inputs = node.get("inputs") or {}
        title = (node.get("_meta") or {}).get("title", "")

        if class_type == MANIFEST_NODE:
            if manifest_found:
                warnings.append(
                    "工作流里有多个 MCPWorkflowInput 节点，只有第一个生效"
                )
                continue
            manifest_found = True
            tool_name = _sanitize_tool_name(
                inputs.get("tool_name") or fallback_tool_name
            )
            description = inputs.get("description") or ""
            output_kind = inputs.get("output_kind") or "auto"
            enabled = bool(inputs.get("enabled", True))
            continue

        if class_type not in PORT_NODES:
            continue

        input_name, kind = PORT_NODES[class_type]
        name = inputs.get("name")
        if not isinstance(name, str) or not name.strip():
            warnings.append(f"节点 {node_id} ({class_type}) 没填端口名，已跳过")
            continue
        name = name.strip()

        if name in seen:
            raise PortError(
                f"端口名重复: '{name}' 同时出现在节点 {seen[name]} 和 {node_id}。"
                "请在节点的 name 字段里改成不同的名字。"
            )
        seen[name] = node_id

        default = inputs.get(input_name)
        if kind == "image":
            # 图片端口的默认值展示 fallback 更有意义
            default = inputs.get("fallback") or None

        minimum = maximum = None
        if kind in ("int", "float"):
            low = _as_number(inputs.get("minimum"))
            high = _as_number(inputs.get("maximum"))
            if low is not None and high is not None and low != high:
                minimum, maximum = low, high

        ports.append(
            Port(
                name=name,
                kind=kind,
                node_id=node_id,
                input_name=input_name,
                default=default,
                required=bool(inputs.get("required_port", kind in ("image", "text"))),
                description=inputs.get("description") or "",
                minimum=minimum,
                maximum=maximum,
                title=title,
            )
        )

    if not manifest_found:
        warnings.append(
            "工作流里没有 MCPWorkflowInput 节点：无法自动命名工具，"
            "也不会被 /mcp/workflows 自动暴露。请加一个该节点并填写 tool_name。"
        )

    ports.sort(key=lambda p: (p.kind != "text", p.name))

    return WorkflowSpec(
        api_prompt=api_prompt,
        ports=ports,
        tool_name=tool_name,
        description=description,
        output_kind=output_kind,
        enabled=enabled,
        warnings=warnings,
        source_format=source_format,
    )


def _sanitize_tool_name(name: str) -> str:
    cleaned = re.sub(r"[^\w.-]+", "_", str(name).strip()).strip("_")
    return cleaned or "workflow"


# ------------------------------------------------------------------ injection


def _coerce(port: Port, value: Any) -> Any:
    """按端口类型做类型转换，顺手把范围夹一下。"""
    if port.kind == "image":
        if isinstance(value, (list, tuple)):
            return "\n".join(str(v) for v in value if str(v).strip())
        return str(value)
    if port.kind == "text":
        if isinstance(value, (list, tuple)):
            return "\n".join(str(v) for v in value)
        return str(value)
    if port.kind == "boolean":
        if isinstance(value, str):
            return value.strip().lower() in ("1", "true", "yes", "on", "是")
        return bool(value)
    if port.kind == "int":
        try:
            result = int(round(float(value)))
        except (TypeError, ValueError) as exc:
            raise PortError(f"端口 '{port.name}' 需要整数，收到 {value!r}") from exc
        if port.minimum is not None:
            result = max(int(port.minimum), result)
        if port.maximum is not None:
            result = min(int(port.maximum), result)
        return result
    if port.kind == "float":
        try:
            result = float(value)
        except (TypeError, ValueError) as exc:
            raise PortError(f"端口 '{port.name}' 需要数字，收到 {value!r}") from exc
        if port.minimum is not None:
            result = max(float(port.minimum), result)
        if port.maximum is not None:
            result = min(float(port.maximum), result)
        return result
    return value


def apply_inputs(
    spec: WorkflowSpec,
    values: Optional[Dict[str, Any]] = None,
    overrides: Optional[Dict[str, Any]] = None,
    strict: bool = True,
    prune_optional: bool = True,
) -> Tuple[Dict[str, Any], List[str]]:
    """把参数注入到 API prompt 的副本上。

    Parameters
    ----------
    values:
        ``{端口名: 值}``，走命名端口，是推荐用法。
    overrides:
        逃生通道 ``{"<节点ID或标题>.<输入名>": 值}``，可以改任意节点的任意 widget，
        用于工作流里没设端口的参数（比如临时改某个 LoRA 强度）。
    strict:
        True 时遇到未知端口名 / 缺必填端口 / override 打空就报错；False 时只记 notes。
    prune_optional:
        True 时，**可选图片端口没传值就把那条支路从图里摘掉**（断开下游连线并删掉端口
        节点）。参考图这类输入「少一张」和「给一张空白图」是完全不同的语义，摘掉才是
        用户想要的：模型不传 ref_image_5，就真的只用 4 张参考图，而不是塞一张全黑图
        去污染条件。

    Notes
    -----
    必填端口（``required_port=True``）只认本次传进来的值。工作流节点上残留的旧值
    **不算**满足条件——否则模型漏传 ``prompt`` 时会拿上次保存的提示词静默出片，
    生成一个看着正常、参数却全错的结果。这也让运行时语义和
    :meth:`WorkflowSpec.input_schema` 里的 ``required`` 保持一致。
    """
    prompt = copy.deepcopy(spec.api_prompt)
    notes: List[str] = []
    values = values or {}
    overrides = overrides or {}

    known = {port.name: port for port in spec.ports}
    unknown = [key for key in values if key not in known]
    if unknown:
        message = (
            f"未知端口: {sorted(unknown)}。"
            f"该工作流可用端口: {sorted(known) or '（无）'}"
        )
        if strict:
            raise PortError(message)
        notes.append(message)

    # 注入：None 表示"没给"，其余一律原样写入（含空字符串——空的负面提示词
    # 是合法需求，不能被节点上的旧值顶回来）。
    for name, value in values.items():
        port = known.get(name)
        if port is None or value is None:
            continue
        node = prompt.get(port.node_id)
        if node is None:
            notes.append(f"端口 '{name}' 指向的节点 {port.node_id} 不在 prompt 里，已跳过")
            continue
        node.setdefault("inputs", {})[port.input_name] = _coerce(port, value)

    missing = sorted(
        port.name
        for port in spec.ports
        if port.required and _is_blank(values.get(port.name))
    )
    if missing:
        message = f"缺少必填端口: {missing}"
        stale = [name for name in missing if _has_stale_value(prompt, known[name])]
        if stale:
            message += (
                f"。注意 {stale} 在工作流里还留着上次保存的值，但必填端口不会自动沿用，"
                "以免静默生成一个用错参数的结果；不想每次都传就把节点的 required_port 取消勾选"
            )
        if strict:
            raise PortError(message)
        notes.append(message)

    for target, value in overrides.items():
        applied = _apply_override(prompt, target, value)
        if not applied:
            message = f"override 目标未命中: '{target}'（格式应为 '节点ID.输入名' 或 '节点标题.输入名'）"
            if strict:
                raise PortError(message)
            notes.append(message)

    if prune_optional:
        for port in spec.ports:
            if port.required or port.kind != "image":
                continue
            if not _is_blank(values.get(port.name)):
                continue
            removed = _prune_branch(prompt, port.node_id)
            if removed:
                notes.append(
                    f"可选端口 '{port.name}' 没传值，已把这条参考支路从图里摘掉"
                    f"（断开 {removed} 处连线）"
                )

    return prompt, notes


def _prune_branch(prompt: Dict[str, Any], node_id: str) -> int:
    """删掉一个端口节点，并断开所有指向它的连线，返回断开的连线数。"""
    key = str(node_id)
    if key not in prompt:
        return 0
    prompt.pop(key, None)
    removed = 0
    for node in prompt.values():
        inputs = node.get("inputs")
        if not isinstance(inputs, dict):
            continue
        for name in list(inputs.keys()):
            value = inputs[name]
            if (
                isinstance(value, (list, tuple))
                and len(value) == 2
                and str(value[0]) == key
            ):
                del inputs[name]
                removed += 1
    return removed


def _is_blank(value: Any) -> bool:
    """判断"等于没给"。注意 ``False`` 和 ``0`` 都是有效值，不算空。"""
    if value is None:
        return True
    if isinstance(value, str):
        return not value.strip()
    if isinstance(value, (list, tuple, dict)):
        return not value
    return False


def _has_stale_value(prompt: Dict[str, Any], port: Port) -> bool:
    """该端口节点上是否还留着上次保存的值（只用于把报错写得更好懂）。"""
    node = prompt.get(port.node_id) or {}
    inputs = node.get("inputs") or {}
    if port.kind == "image":
        return bool(inputs.get("source") or inputs.get("fallback"))
    return not _is_blank(inputs.get(port.input_name))


def _split_override_target(
    prompt: Dict[str, Any], target: str
) -> Optional[Tuple[List[str], str]]:
    """把 override 目标切成 ``(命中的节点ID列表, 输入名)``。

    输入名自己可能带点号（动态输入组，如 ``136.ref_images.ref_image_0``），
    所以从左往右找第一个能匹配上节点的前缀，剩下的整段都算输入名。
    """
    titles: Dict[str, List[str]] = {}
    for node_id, node in prompt.items():
        title = (node.get("_meta") or {}).get("title")
        if title:
            titles.setdefault(title, []).append(node_id)

    positions = [i for i, char in enumerate(target) if char == "."]
    for index in positions:
        prefix = target[:index].strip()
        suffix = target[index + 1 :].strip()
        if not prefix or not suffix:
            continue
        if prefix in prompt:
            return [prefix], suffix
        if prefix in titles:
            return titles[prefix], suffix
    return None


def _apply_override(prompt: Dict[str, Any], target: str, value: Any) -> bool:
    """支持 ``12.seed``、``Int (Full).value``、``136.ref_images.ref_image_0`` 等写法。"""
    resolved = _split_override_target(prompt, target)
    if not resolved:
        return False
    node_ids, input_name = resolved
    for node_id in node_ids:
        prompt[node_id].setdefault("inputs", {})[input_name] = value
    return bool(node_ids)
