"""UI workflow (nodes/links 图结构) -> API prompt (扁平 class_type/inputs 字典)。

ComfyUI 的 ``/prompt`` 接口只接受 API 格式，而用户在界面里保存/分享的是 UI 格式。
本模块把 UI 格式转成 API 格式，这样 MCP 侧可以直接吃用户从界面保存的工作流，
不必要求用户手动 "Export (API)"。

需要正确处理的几件事（都是踩过的坑）：

1. **点路径动态输入（Autogrow）**：ComfyUI 0.33+ 的可增长输入组在 API 里必须用扁平
   点路径键，例如 ``ref_images.ref_image_0``、``values.a``、``format.codec``。
   既不能嵌套 dict，也不能写成 ``ref_images_0``。节点 ``inputs`` 数组里的 ``name``
   字段本身就是这个点路径，所以直接拿它当 API 的键即可。
2. **widget 提升为插槽**：界面上可以把 widget（如 ``steps``）转成输入插槽再连线。
   此时同一个名字在 API 里要变成 ``["142", 0]`` 这样的引用而不是字面值。
3. **bypass (mode=4) 与 mute (mode=2)**：bypass 要按类型把输入透传给输出，
   mute 相当于节点不存在。
4. **纯前端虚拟节点**：``Reroute`` 需要透传，``Note`` / ``MarkdownNote`` 要丢掉，
   旧版 ``PrimitiveNode`` 要塌缩成字面值。注意 ``PrimitiveInt`` / ``PrimitiveFloat``
   / ``PrimitiveStringMultiline`` / ``PrimitiveBoolean`` 是**真实后端节点**，不要误伤。
"""

from __future__ import annotations

import copy
from typing import Any, Dict, List, Optional, Tuple

# 纯前端节点：不会出现在 API prompt 里
REROUTE_TYPES = {"Reroute", "RerouteNode", "ReroutePrimitive", "Reroute (rgthree)"}
DROP_TYPES = {
    "Note",
    "MarkdownNote",
    "Note Plus (mtb)",
    "PreviewAny",  # 纯 UI 预览，保留也无害，但默认丢弃可减少无谓执行
}
# 旧版前端 Primitive（会把值塞进下游 widget），与后端 PrimitiveInt 等不同
LEGACY_PRIMITIVE_TYPES = {"PrimitiveNode", "PrimitiveString"}

# widgets_values_named 里可能出现但不是真实输入的键
UI_ONLY_WIDGETS = {
    "upload",
    "control_after_generate",
    "control_before_generate",
    "image_upload",
    "choose file to upload",
}

MODE_ALWAYS = 0
MODE_ON_EVENT = 1
MODE_NEVER = 2  # mute
MODE_BYPASS = 4


class ConversionError(Exception):
    """工作流无法转换成 API 格式。"""


class _Literal:
    """哨兵：表示这条连线塌缩成了一个字面值（来自旧版 PrimitiveNode）。"""

    __slots__ = ("value",)

    def __init__(self, value: Any) -> None:
        self.value = value


def is_api_format(data: Any) -> bool:
    """判断是否已经是 API 格式。

    API 格式是 ``{"3": {"class_type": ..., "inputs": {...}}, ...}``；
    UI 格式一定带 ``nodes`` 列表。
    """
    if not isinstance(data, dict):
        return False
    if "nodes" in data and isinstance(data.get("nodes"), list):
        return False
    if not data:
        return False
    # 允许 {"prompt": {...}} 这种包装
    for value in data.values():
        if isinstance(value, dict) and "class_type" in value:
            return True
    return False


def unwrap_workflow(data: Any) -> Any:
    """剥掉常见的外层包装（如 ``{"workflow": ...}`` / ``{"prompt": ...}``）。"""
    if isinstance(data, dict):
        for key in ("workflow", "prompt", "workflow_api", "output"):
            inner = data.get(key)
            if isinstance(inner, dict) and (
                "nodes" in inner or is_api_format(inner)
            ):
                return inner
    return data


class GraphConverter:
    """把 UI 图转成 API prompt。

    Parameters
    ----------
    graph:
        UI 格式工作流（含 ``nodes`` / ``links``）。
    object_info:
        可选，``{class_type: {"input": {"required": {...}, "optional": {...}}}}``。
        只在工作流的 ``inputs`` 数组里**没有** widget 条目（较老的导出格式）时才需要，
        用来按顺序把 ``widgets_values`` 列表映射回参数名。
        在 ComfyUI 进程内可以用 ``build_object_info()`` 从 NODE_CLASS_MAPPINGS 生成。
    """

    def __init__(
        self,
        graph: Dict[str, Any],
        object_info: Optional[Dict[str, Any]] = None,
    ) -> None:
        graph = unwrap_workflow(graph)
        if not isinstance(graph, dict) or not isinstance(graph.get("nodes"), list):
            raise ConversionError("不是有效的 UI 格式工作流：缺少 nodes 列表")
        self.graph = graph
        self.object_info = object_info or {}
        self.nodes: Dict[Any, Dict[str, Any]] = {}
        for node in graph["nodes"]:
            if isinstance(node, dict) and node.get("id") is not None:
                self.nodes[node["id"]] = node
        self.link_map: Dict[Any, Tuple[Any, int, Optional[str]]] = {}
        self._index_links(graph.get("links") or [])
        self.warnings: List[str] = []

    # ------------------------------------------------------------------ links

    def _index_links(self, links: Any) -> None:
        """建立 link_id -> (源节点, 源插槽, 类型) 索引。

        links 有两种序列化形态：数组 ``[id, from, fslot, to, tslot, type]``
        和对象 ``{"id":..., "origin_id":...}``。
        """
        for link in links:
            try:
                if isinstance(link, (list, tuple)):
                    if len(link) < 5:
                        continue
                    lid, from_node, from_slot = link[0], link[1], link[2]
                    ltype = link[5] if len(link) > 5 else None
                elif isinstance(link, dict):
                    lid = link.get("id")
                    from_node = link.get("origin_id")
                    from_slot = link.get("origin_slot")
                    ltype = link.get("type")
                else:
                    continue
                if lid is None or from_node is None:
                    continue
                self.link_map[lid] = (from_node, int(from_slot or 0), ltype)
            except (TypeError, ValueError):
                continue

    def _input_link(self, node: Dict[str, Any], slot: int) -> Optional[Any]:
        inputs = node.get("inputs") or []
        if 0 <= slot < len(inputs):
            return inputs[slot].get("link")
        return None

    # -------------------------------------------------------------- resolving

    def _resolve_link(self, link_id: Any, _depth: int = 0) -> Optional[Any]:
        """把一条连线解析成 ``[node_id, slot]``、``_Literal`` 或 None。

        None 表示上游被 mute 掉了 / 断链。
        """
        if _depth > 64:
            raise ConversionError("解析连线时检测到环或过深的 Reroute 链")
        entry = self.link_map.get(link_id)
        if entry is None:
            return None
        node_id, slot, ltype = entry
        node = self.nodes.get(node_id)
        if node is None:
            return None

        node_type = node.get("type")
        mode = node.get("mode", MODE_ALWAYS)

        # Reroute：透传第 0 个输入
        if node_type in REROUTE_TYPES:
            upstream = self._input_link(node, 0)
            if upstream is None:
                return None
            return self._resolve_link(upstream, _depth + 1)

        # 旧版前端 Primitive：塌缩成字面值
        if node_type in LEGACY_PRIMITIVE_TYPES:
            values = node.get("widgets_values") or []
            return _Literal(values[0] if values else None)

        if node_type in DROP_TYPES:
            return None

        if mode == MODE_NEVER:
            return None

        if mode == MODE_BYPASS:
            upstream = self._bypass_source(node, slot, ltype)
            if upstream is None:
                return None
            return self._resolve_link(upstream, _depth + 1)

        return [str(node_id), slot]

    def _bypass_source(
        self, node: Dict[str, Any], out_slot: int, ltype: Optional[str]
    ) -> Optional[Any]:
        """bypass 节点按类型把输出映射回同类型的输入。

        规则与 ComfyUI 前端一致：取该类型输出中的第 k 个，对应该类型输入中的第 k 个；
        输入不够时退回该类型的最后一个输入。
        """
        outputs = node.get("outputs") or []
        if ltype is None and 0 <= out_slot < len(outputs):
            ltype = outputs[out_slot].get("type")
        if ltype is None:
            return None

        same_type_outputs = [
            i for i, o in enumerate(outputs) if o.get("type") == ltype
        ]
        try:
            k = same_type_outputs.index(out_slot)
        except ValueError:
            k = 0

        inputs = node.get("inputs") or []
        candidates = [
            inp
            for inp in inputs
            if inp.get("type") == ltype and inp.get("link") is not None
        ]
        if not candidates:
            return None
        chosen = candidates[k] if k < len(candidates) else candidates[-1]
        return chosen.get("link")

    # --------------------------------------------------------------- widgets

    def _widget_values(self, node: Dict[str, Any]) -> Dict[str, Any]:
        """取出 ``widget 名 -> 值`` 映射。"""
        named = node.get("widgets_values_named")
        if isinstance(named, dict):
            return dict(named)
        values = node.get("widgets_values")
        if isinstance(values, dict):
            return dict(values)
        if isinstance(values, list):
            return self._positional_widgets(node, values)
        return {}

    def _positional_widgets(
        self, node: Dict[str, Any], values: List[Any]
    ) -> Dict[str, Any]:
        """老格式兜底：按 INPUT_TYPES 顺序把 widgets_values 列表映射回名字。"""
        node_type = node.get("type")
        spec = self.object_info.get(node_type)
        if not spec:
            if values:
                self.warnings.append(
                    f"节点 {node.get('id')} ({node_type}) 只有位置化的 widgets_values，"
                    "且缺少 object_info，无法可靠映射参数名；建议在 ComfyUI 里重新保存工作流"
                )
            return {}

        order = _widget_input_order(spec)
        result: Dict[str, Any] = {}
        cursor = 0
        for name, opts in order:
            if cursor >= len(values):
                break
            result[name] = values[cursor]
            cursor += 1
            # seed / noise_seed 这类带 control_after_generate 的 widget 会多占一格
            if isinstance(opts, dict) and opts.get("control_after_generate"):
                cursor += 1
            elif name in ("seed", "noise_seed") and cursor < len(values):
                if isinstance(values[cursor], str) and values[cursor] in (
                    "fixed",
                    "increment",
                    "decrement",
                    "randomize",
                ):
                    cursor += 1
        return result

    # --------------------------------------------------------------- convert

    def convert(self) -> Dict[str, Any]:
        """返回 API 格式 prompt。"""
        api: Dict[str, Any] = {}

        for node_id, node in self.nodes.items():
            node_type = node.get("type")
            mode = node.get("mode", MODE_ALWAYS)

            if node_type in REROUTE_TYPES or node_type in DROP_TYPES:
                continue
            if node_type in LEGACY_PRIMITIVE_TYPES:
                continue
            if mode in (MODE_NEVER, MODE_BYPASS):
                continue
            if not node_type:
                continue

            inputs = self._build_inputs(node)
            entry: Dict[str, Any] = {
                "class_type": node_type,
                "inputs": inputs,
            }
            meta_title = node.get("title")
            if meta_title:
                entry["_meta"] = {"title": meta_title}
            api[str(node_id)] = entry

        if not api:
            raise ConversionError("转换结果为空：工作流里没有可执行节点")
        return api

    def _build_inputs(self, node: Dict[str, Any]) -> Dict[str, Any]:
        widget_values = self._widget_values(node)
        declared = node.get("inputs") or []
        # inputs 数组里是否已经包含 widget 条目？新版格式会包含，此时它是权威来源。
        has_widget_entries = any("widget" in inp for inp in declared if isinstance(inp, dict))

        inputs: Dict[str, Any] = {}

        for inp in declared:
            if not isinstance(inp, dict):
                continue
            # 关键：name 本身就是 API 键，动态输入组的点路径原样保留
            name = inp.get("name")
            if not name:
                continue
            link_id = inp.get("link")
            widget_meta = inp.get("widget")

            if link_id is not None:
                resolved = self._resolve_link(link_id)
                if isinstance(resolved, _Literal):
                    inputs[name] = resolved.value
                elif resolved is not None:
                    inputs[name] = resolved
                elif widget_meta:
                    # 上游被 mute 了，但它本来是个 widget，退回字面值
                    widget_name = widget_meta.get("name", name)
                    if widget_name in widget_values:
                        inputs[name] = widget_values[widget_name]
                # 断链且非 widget：留空，交给 ComfyUI 自己报缺参数
                continue

            if widget_meta:
                widget_name = widget_meta.get("name", name)
                if widget_name in widget_values:
                    inputs[name] = widget_values[widget_name]
                elif name in widget_values:
                    inputs[name] = widget_values[name]

        if not has_widget_entries:
            # 老格式：widget 值不在 inputs 数组里，补进来
            spec = self.object_info.get(node.get("type"))
            valid = _valid_input_names(spec) if spec else None
            for key, value in widget_values.items():
                if key in inputs or key in UI_ONLY_WIDGETS or key.startswith("$$"):
                    continue
                if valid is not None and key not in valid:
                    continue
                inputs[key] = value

        return inputs


def _widget_input_order(spec: Dict[str, Any]) -> List[Tuple[str, Any]]:
    """从 object_info 推导 widget 的顺序（跳过纯插槽类型）。"""
    input_spec = spec.get("input") or {}
    order: List[Tuple[str, Any]] = []
    explicit_order = (spec.get("input_order") or {})

    for section in ("required", "optional"):
        section_spec = input_spec.get(section) or {}
        names = explicit_order.get(section) or list(section_spec.keys())
        for name in names:
            entry = section_spec.get(name)
            if not isinstance(entry, (list, tuple)) or not entry:
                continue
            type_def = entry[0]
            opts = entry[1] if len(entry) > 1 and isinstance(entry[1], dict) else {}
            if opts.get("forceInput"):
                continue
            # COMBO 是列表；标量 widget 类型如下
            if isinstance(type_def, list):
                order.append((name, opts))
            elif type_def in ("INT", "FLOAT", "STRING", "BOOLEAN", "COMBO"):
                order.append((name, opts))
    return order


def _valid_input_names(spec: Dict[str, Any]) -> set:
    input_spec = spec.get("input") or {}
    names = set()
    for section in ("required", "optional"):
        names.update((input_spec.get(section) or {}).keys())
    return names


def build_object_info() -> Dict[str, Any]:
    """在 ComfyUI 进程内生成 object_info（只取 input / input_order）。

    两条路都要走通，否则「界面里存的工作流」会静默丢参数：

    * **V3 节点**（``io.ComfyNode`` 子类，ComfyUI 0.3x 起的内置节点大量改成这种）
      只有 ``GET_SCHEMA()``，没有 ``INPUT_TYPES()``，必须用 ComfyUI 自己的
      ``GET_NODE_INFO_V1()`` 翻译成 V1 结构，否则这些节点会整块缺席。
    * **传统节点**（包括本插件的 6 个 MCP 节点）继续读 ``INPUT_TYPES()``。

    为什么重要：UI 格式工作流里，``widgets_values`` 有时只有一个纯列表，
    没有 ``widgets_values_named``。此时只能靠 object_info 的顺序把值映射回名字，
    缺一个节点就等于那一整块参数被丢掉——编译出来的图看着正常、参数却全是默认值。
    """
    try:
        import nodes as comfy_nodes  # type: ignore
    except Exception:  # pragma: no cover - 只在 ComfyUI 里可用
        return {}

    internal_base = None
    try:
        from comfy_api.internal import _ComfyNodeInternal  # type: ignore

        internal_base = _ComfyNodeInternal
    except Exception:  # noqa: BLE001 - 老版本 ComfyUI 没有这层
        internal_base = None

    info: Dict[str, Any] = {}
    for name, cls in getattr(comfy_nodes, "NODE_CLASS_MAPPINGS", {}).items():
        entry: Dict[str, Any] = {}
        raw_v1: Optional[Dict[str, Any]] = None
        if internal_base is not None and isinstance(cls, type) and issubclass(cls, internal_base):
            try:
                v1 = cls.GET_NODE_INFO_V1()
                if isinstance(v1, dict) and isinstance(v1.get("input"), dict):
                    raw_v1 = v1
                    entry["input"] = v1["input"]
                    order = v1.get("input_order")
                    entry["input_order"] = (
                        order
                        if isinstance(order, dict)
                        else {key: list(value.keys()) for key, value in v1["input"].items()}
                    )
            except Exception:  # noqa: BLE001
                entry = {}
        elif hasattr(cls, "INPUT_TYPES"):
            try:
                input_types = cls.INPUT_TYPES()
            except Exception:  # noqa: BLE001
                continue
            entry["input"] = {
                section: input_types[section]
                for section in ("required", "optional")
                if isinstance(input_types.get(section), dict)
            }
            entry["input_order"] = {
                section: list(input_types[section].keys())
                for section in ("required", "optional")
                if isinstance(input_types.get(section), dict)
            }
        if entry.get("input"):
            _fill_outputs(entry, cls, raw_v1)
            info[name] = entry

    return info


def _fill_outputs(
    entry: Dict[str, Any], cls: Any, raw_v1: Optional[Dict[str, Any]] = None
) -> None:
    """补上输出槽位信息。

    UI→API 转换只要 ``input`` 就够，但**图校验要看输出**：
    ``["1", 2]`` 这个引用合不合法，取决于节点到底有几个输出。
    少了这一层，插件内校验会得出「CheckpointLoaderSimple 只有 0 个输出」
    这种荒谬结论，而同样的图在 stdio 版（走 HTTP 拿原生 object_info）却正常。

    两条来源：V3 节点的 ``GET_NODE_INFO_V1()`` 里本来就有，
    传统节点则读 ``RETURN_TYPES`` / ``RETURN_NAMES`` / ``OUTPUT_NODE``。
    """
    source = raw_v1 or {}
    outputs = source.get("output")
    if outputs is None:
        outputs = getattr(cls, "RETURN_TYPES", []) or []
    entry["output"] = list(outputs)

    names = source.get("output_name")
    if names is None:
        names = getattr(cls, "RETURN_NAMES", None)
    entry["output_name"] = list(names) if names else list(entry["output"])

    entry["output_node"] = bool(
        source.get("output_node", getattr(cls, "OUTPUT_NODE", False))
    )
    if "output_is_list" in source:
        entry["output_is_list"] = source["output_is_list"]


def to_api_prompt(
    workflow: Dict[str, Any],
    object_info: Optional[Dict[str, Any]] = None,
) -> Tuple[Dict[str, Any], List[str]]:
    """统一入口：UI 格式或 API 格式都吃，返回 ``(api_prompt, warnings)``。"""
    data = unwrap_workflow(workflow)
    if is_api_format(data):
        return copy.deepcopy(data), []
    converter = GraphConverter(data, object_info=object_info)
    api = converter.convert()
    return api, converter.warnings
